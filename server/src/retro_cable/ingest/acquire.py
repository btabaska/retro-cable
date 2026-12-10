"""Ask for carried titles that have no files: `python -m retro_cable.ingest acquire` (M4).

The rig runs it after the scan and before normalize, only with RC_ACQUIRE=1. A show some
channel carries (YAML carriage, the /admin overlay here, and with RC_PRIORITY_URL the shows
on the mini's /admin channels) that has no source file in any scanned root and no encode is
added to sonarr-livetv; such a movie to radarr-livetv. Those two are the NAS's Live TV twins
of the Plex instances: they download into the LiveTV share (`sources/tv`, `sources/movies`),
which Plex never sees, and they are not Seerr servers. Once an encode is whole, normalize
deletes the download (see normalize.delete_sources_under). Radarr's "unmonitor deleted movies"
keeps it from fetching that again; in sonarr-livetv acquire unmonitors the episodes itself
(unmonitor_encoded).

Rules:
- A title is identified by an id: the TMDB id the catalog has from Brandon's lineup
  (overrides.yaml `tmdb_id`, the admin overlay's ids, or the mini's library item; `tv:N` for
  a show, `movie:N` for a movie, the other kind is ignored), else one the library has
  (TheTVDB or TMDB, from a Plex import). Failing that, by a lookup on its title and
  first-aired year (the lineup's `year` first, then the library's) that has exactly one
  exact match. Without a year, or with none or several matches, it is reported as
  unresolved: never a guess.
- A show whose title an uncarried show with files has, or has plus a qualifier (`Justice
  League (Unlimited)` or `Justice League 2001` for `Justice League`), is probably on the NAS
  in a folder the scan couldn't match: it is reported, not requested. More words make another
  show (`House Of The Dragon` is not `House`).
- A TV movie made of a series' episodes (overrides.yaml `episodes_of`) is never asked of
  Radarr: it comes down with the series, and `ingest assemble` joins it. With the series'
  `tvdb_id` (no channel carries it), the seasons holding those episodes are asked of Sonarr
  as for `part_of`, until any of them has files.
- Titles already in the instance (by tvdbId or tmdbId) are skipped, so a rerun adds nothing.
  A carried series sonarr-livetv has with nothing to search for is refreshed (no episodes)
  or monitored again (none monitored, no files): see _fill_empty.
- An instance whose root folders are not exactly `/tv` (Sonarr) or `/movies` (Radarr) is
  refused before anything is looked up: that is how a Plex instance would look.
- The quality profile is found by name (`LiveTV SD`), never by id.
- Seasons of carried shows that can never air are unmonitored in sonarr-livetv: they began
  after the last simulated day (Dec 31 2010) and the show is on no moved dates (a pretend
  premiere anywhere, or a US debut). Seasons a part_of or episodes_of show needs are kept.
  Sonarr then adds no new seasons of that show, and unfinished downloads holding only those
  seasons are cancelled (see trim_seasons).
- A finished download leaves sonarr-livetv's queue once nothing Sonarr imported from it is
  left under the LiveTV share's sources/tv (`livetv_tv`): normalize encoded and deleted all
  of it. A pack with fewer files than the episodes it was grabbed for otherwise stays queued
  (importPending), and Sonarr imports a deleted episode again from the seeding torrent. The
  torrent stays in Deluge, relabelled sonarr-livetv-imported for the reaper, and nothing is
  searched for again (see release_imported).
- radarr-livetv and sonarr-livetv are asked to search their missing movies and seasons
  again, a few each pass (they search a title only when it is added, and their RSS sync sees
  only new posts), in rotation: a season or movie whose last search grabbed nothing waits
  behind the rest, so IPTorrents' 200 queries a day reach every one (see search_missing).
- With search off (RC_ACQUIRE_SEARCH=off, Nov 12 2026: the seedbox was at its quota with
  its private-tracker downloads held) titles are still added, but nothing is searched.
- `dry_run` only reads (GET); nothing is added, changed, cancelled or searched.

The API keys travel in a header (ingest/http.py) and never appear in output or a repr.
"""

import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from retro_cable.admin import store
from retro_cable.catalog import Catalog
from retro_cable.catalog.models import TMDB_REF
from retro_cable.catalog.overlay import apply_overlay
from retro_cable.ingest.http import Request
from retro_cable.ingest.plex import normalize_title
from retro_cable.ingest.scan import show_title

SONARR, RADARR = "sonarr-livetv", "radarr-livetv"
PROFILE = "LiveTV SD"
SONARR_ROOT, RADARR_ROOT = "/tv", "/movies"
_YEAR = re.compile(r"\(((?:19|20)\d{2})\)\s*$")
_TMDB = re.compile(TMDB_REF)
# A folder's trailing qualifier: `(Unlimited)`, `[DVD]`, `2018`. More words are another show.
_QUALIFIER = re.compile(r"\s*(\([^()]*\)|\[[^\[\]]*\]|\b(?:19|20)\d{2})\s*$")
_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError)


def _key(title: str) -> str:
    return normalize_title(_YEAR.sub("", title))


def _year_in(title: str | None) -> int | None:
    m = _YEAR.search(title or "")
    return int(m[1]) if m else None


def tmdb_number(ref: object, kind: str) -> int | None:
    """The number of a lineup TMDB id (`tv:N` / `movie:N`) of this kind, else None."""
    if not isinstance(ref, str) or not _TMDB.match(ref):
        return None
    prefix, number = ref.split(":")
    return int(number) if prefix == ("tv" if kind == "show" else "movie") else None


@dataclass(frozen=True)
class Wanted:
    id: str
    title: str
    kind: Literal["show", "movie"]
    year: int | None = None  # first aired (shows) or released (movies)
    tmdb_id: int | None = None
    tvdb_id: int | None = None
    titles: tuple[str, ...] = ()  # other names that count as exact (overrides.yaml plex_title)
    # An uncarried show with files whose title is this one or starts with it (`Justice
    # League (Unlimited)` for `Justice League`): likely this show in a folder the scan
    # couldn't match, so it is not requested.
    on_nas_as: str | None = None
    # overrides.yaml part_of: (the series' TheTVDB id, its seasons this show is)
    part_of: tuple[int, tuple[int, ...]] | None = None

    def keys(self) -> set[str]:
        return {_key(t) for t in (self.title, *self.titles)}


def _on_nas_as(keys: set[str], others: Mapping[str, str]) -> str | None:
    for _, title in sorted(others.items()):
        if _key(_QUALIFIER.sub("", title)) in keys:
            return title
    return None


def wanted(
    db: sqlite3.Connection, catalog: Catalog, extra: Iterable[Mapping[str, Any]] = ()
) -> tuple[list[Wanted], int, list[str]]:
    """(carried titles with no source file and no encode, by id; how many carried titles
    have files or encodes; carried ids overrides.yaml excludes). `extra` is the mini's
    /api/admin/library items; those on a channel count as carried."""
    effective = apply_overlay(catalog, store.head(db).overlay)
    excluded_ids = {o.show for o in effective.overrides.shows if o.exclude}
    plex_titles = {o.show: o.plex_title for o in effective.overrides.shows if o.plex_title}
    lineup = {o.show: (o.tmdb_id, o.year) for o in effective.overrides.shows}
    part_of = {o.show: o.part_of for o in effective.overrides.shows if o.part_of}
    from_episodes = {o.show: o.episodes_of for o in effective.overrides.shows if o.episodes_of}
    carried: dict[str, tuple[str, Literal["show", "movie"]]] = {}
    for c in effective.carriage.carriage:
        carried.setdefault(c.show, (c.title, c.kind))
    mini_years: dict[str, int] = {}
    mini_files: set[str] = set()
    for item in extra:
        ident = str(item.get("id") or "")
        if not ident or not item.get("channels"):
            continue
        kind: Literal["show", "movie"] = "movie" if item.get("kind") == "movie" else "show"
        carried.setdefault(ident, (str(item.get("title") or ident), kind))
        if isinstance(item.get("first_year"), int):
            mini_years[ident] = item["first_year"]
        if ident not in lineup:  # the mini's effective overrides: the builder's ids too
            year = item.get("year")
            lineup[ident] = (item.get("tmdb_id"), year if isinstance(year, int) else None)
        if isinstance(item.get("episodes"), int) and item["episodes"] > 0:
            mini_files.add(ident)

    has = "file_path IS NOT NULL OR media_path IS NOT NULL"
    seasons_with = {
        (r[0], r[1])
        for r in db.execute(f"SELECT DISTINCT show_id, season FROM episodes WHERE {has}")
    }
    shows_with = {show for show, _ in seasons_with}
    movies_with = {r[0] for r in db.execute(f"SELECT id FROM movies WHERE {has}")}
    shows = {r["id"]: r for r in db.execute("SELECT id, title, year, tmdb_id, tvdb_id FROM shows")}
    movies = {r["id"]: r for r in db.execute("SELECT id, year, tmdb_id FROM movies")}
    uncarried = {
        _key(shows[i]["title"]): shows[i]["title"]
        for i in shows_with
        if i not in carried and i in shows
    }

    found: list[Wanted] = []
    with_files = 0
    excluded: list[str] = []
    for ident in sorted(carried):
        title, kind = carried[ident]
        if ident in excluded_ids:
            excluded.append(ident)
            continue
        part = part_of.get(ident) if kind == "show" else None
        on_disk = (
            any((part.show, s) in seasons_with for s in part.seasons)
            if part is not None
            else ident in (shows_with if kind == "show" else movies_with)
        )
        if ident in mini_files or on_disk:
            with_files += 1
            continue
        if kind == "movie" and ident in from_episodes:  # comes with its series (assemble)
            of = from_episodes[ident]
            seasons = tuple(sorted({int(e[1:].split("E")[0]) for e in of.episodes}))
            if of.tvdb_id is not None and not any((of.show, s) in seasons_with for s in seasons):
                # A series no channel carries: its seasons are asked of Sonarr, like part_of.
                found.append(Wanted(ident, title, "show", part_of=(of.tvdb_id, seasons)))
            continue
        if part is not None:  # asked for by season from the series, never by its own title
            found.append(Wanted(ident, title, kind, part_of=(part.tvdb_id, tuple(part.seasons))))
            continue
        row = (shows if kind == "show" else movies).get(ident)
        plex_title = plex_titles.get(ident)
        ref, lineup_year = lineup.get(ident, (None, None))
        year = (
            lineup_year
            or (row["year"] if row is not None else None)
            or _year_in(plex_title)
            or _year_in(title)
            or mini_years.get(ident)
        )
        w = Wanted(
            ident,
            title,
            kind,
            year,
            tmdb_id=tmdb_number(ref, kind) or (row["tmdb_id"] if row is not None else None),
            tvdb_id=row["tvdb_id"] if row is not None and kind == "show" else None,
            titles=(plex_title,) if plex_title else (),
        )
        if kind == "show":
            w = replace(w, on_nas_as=_on_nas_as(w.keys(), uncarried))
        found.append(w)
    return found, with_files, excluded


@dataclass
class InstanceReport:
    instance: str
    error: str | None = None  # nothing was added: unset, refused or unreachable
    added: list[dict[str, Any]] = field(default_factory=list)  # in a dry run: would add
    present: list[str] = field(default_factory=list)  # already in the instance
    unresolved: list[dict[str, str]] = field(default_factory=list)
    failed: list[dict[str, str]] = field(default_factory=list)  # the add was refused
    # Seasons unmonitored because they can never air (sonarr-livetv; see trim_seasons): id,
    # title, seasons and (not in a dry run) how many unfinished downloads were cancelled.
    trimmed: list[dict[str, Any]] = field(default_factory=list)
    # Finished downloads taken out of sonarr-livetv's queue (in a dry run: would be): title,
    # and how many files Sonarr had imported from it (see release_imported).
    released: list[dict[str, Any]] = field(default_factory=list)
    # Present series with nothing to search for (sonarr-livetv; see _fill_empty), in a dry
    # run: would be. Refreshed: it had no episodes. Remonitored: none monitored, no files.
    refreshed: list[dict[str, str]] = field(default_factory=list)
    remonitored: list[dict[str, str]] = field(default_factory=list)
    # Episodes unmonitored because the rig encoded them and deleted their download (see
    # unmonitor_encoded): id, title and how many.
    unmonitored: list[dict[str, Any]] = field(default_factory=list)
    searched_missing: bool = False  # asked to search its missing movies or episodes again
    # What this pass searched (see search_missing): "NOVA S3", "Bejewelled", with "(N empty)"
    # for one whose last N searches grabbed nothing.
    searched: list[str] = field(default_factory=list)


@dataclass
class AcquireReport:
    dry_run: bool
    with_files: int  # carried titles that already have files or encodes
    excluded: list[str]
    shows: InstanceReport
    movies: InstanceReport
    searching: bool = True  # False: RC_ACQUIRE_SEARCH=off, nothing was searched (see acquire)

    @property
    def ok(self) -> bool:
        return self.shows.error is None and self.movies.error is None


Resolved = tuple[dict[str, Any], str] | str  # (the instance's record, how) or why not


def _unique(hits: list[dict[str, Any]], how: str, w: Wanted) -> Resolved:
    if len(hits) == 1:
        return hits[0], how
    if not hits:
        return f"no exact match for {w.title} ({w.year})"
    return f"{len(hits)} exact matches for {w.title} ({w.year})"


def _by_title(request: Request, path: str, id_field: str, w: Wanted) -> Resolved:
    if w.year is None:
        return "no first-aired year known"
    results = request("GET", path, {"term": w.title}, None) or []
    keys = w.keys()
    hits = [
        r
        for r in results
        if isinstance(r, dict)
        and r.get(id_field)
        and _key(str(r.get("title", ""))) in keys
        and r.get("year") == w.year
    ]
    return _unique(hits, "title+year", w)


def resolve_series(request: Request, w: Wanted) -> Resolved:
    for value, name in ((w.tvdb_id, "tvdb"), (w.tmdb_id, "tmdb")):
        if not value:
            continue
        results = request("GET", "/api/v3/series/lookup", {"term": f"{name}:{value}"}, None)
        # Only a result with the same id: Sonarr answers a `tmdb:N` it can't map with the
        # series whose TheTVDB id is N (and TMDB id 0).
        own = "tvdbId" if name == "tvdb" else "tmdbId"
        hits = [
            r
            for r in results or []
            if isinstance(r, dict) and r.get("tvdbId") and r.get(own) == value
        ]
        if len(hits) == 1:
            return hits[0], name
    return _by_title(request, "/api/v3/series/lookup", "tvdbId", w)


def resolve_movie(request: Request, w: Wanted) -> Resolved:
    if w.tmdb_id:
        try:
            hit = request("GET", "/api/v3/movie/lookup/tmdb", {"tmdbId": str(w.tmdb_id)}, None)
        except OSError:  # 404: not a TMDB movie id after all
            hit = None
        if isinstance(hit, dict) and hit.get("tmdbId") == w.tmdb_id:
            return hit, "tmdb"
    return _by_title(request, "/api/v3/movie/lookup", "tmdbId", w)


def series_body(record: Mapping[str, Any], profile: int) -> dict[str, Any]:
    body = {k: v for k, v in record.items() if k != "id"}
    return body | {
        "qualityProfileId": profile,
        "rootFolderPath": SONARR_ROOT,
        "monitored": True,
        "seasonFolder": True,
        "addOptions": {
            "monitor": "all",
            "searchForMissingEpisodes": True,
            "searchForCutoffUnmetEpisodes": False,
        },
    }


def movie_body(record: Mapping[str, Any], profile: int) -> dict[str, Any]:
    body = {k: v for k, v in record.items() if k != "id"}
    return body | {
        "qualityProfileId": profile,
        "rootFolderPath": RADARR_ROOT,
        "monitored": True,
        "minimumAvailability": "released",
        "addOptions": {"searchForMovie": True, "monitor": "movieOnly"},
    }


@dataclass(frozen=True)
class _Instance:
    name: str
    env: str
    root: str
    resource: str  # /api/v3/<resource>: list and add
    id_field: str
    report_id: str
    resolve: Callable[[Request, Wanted], Resolved]
    body: Callable[[Mapping[str, Any], int], dict[str, Any]]


SONARR_API = _Instance(SONARR, "RC_SONARR_LIVETV", SONARR_ROOT, "series", "tvdbId", "tvdb_id",
                       resolve_series, series_body)  # fmt: skip
RADARR_API = _Instance(RADARR, "RC_RADARR_LIVETV", RADARR_ROOT, "movie", "tmdbId", "tmdb_id",
                       resolve_movie, movie_body)  # fmt: skip


def _add(
    api: _Instance,
    request: Request | None,
    items: list[Wanted],
    report: InstanceReport,
    dry_run: bool,
    search: bool = True,
) -> None:
    if not items:
        return  # nothing wanted: the instance isn't asked anything
    if request is None:
        report.error = f"set {api.env}_URL and {api.env}_KEY"
        return
    try:
        roots = sorted(
            str(r.get("path", "")).rstrip("/") or "/"
            for r in request("GET", "/api/v3/rootfolder", None, None) or []
        )
        if roots != [api.root]:
            report.error = (
                f"{api.name}'s root folders are {roots}, not exactly ['{api.root}']: refusing"
                " to add anything (a Plex instance?)"
            )
            return
        profiles = request("GET", "/api/v3/qualityprofile", None, None) or []
        profile = next((int(p["id"]) for p in profiles if p.get("name") == PROFILE), None)
        if profile is None:
            report.error = f"{api.name} has no quality profile named '{PROFILE}'"
            return
        existing = request("GET", f"/api/v3/{api.resource}", None, None) or []
        have = {int(x.get(api.id_field) or 0) for x in existing} - {0}
        records = {int(x.get(api.id_field) or 0): x for x in existing}
    except _ERRORS as err:
        report.error = f"{api.name}: {err}"
        return

    for w in items:
        if w.part_of is not None:
            _add_seasons(request, w, report, dry_run, profile, records, search)
            continue
        if w.on_nas_as is not None:
            report.unresolved.append({"id": w.id, "title": w.title, "reason": (
                f"may be on the NAS already as '{w.on_nas_as}': give it a plex_title in"
                f" overrides.yaml, or add it to {api.name} by hand")})  # fmt: skip
            continue
        try:
            resolved = api.resolve(request, w)
        except _ERRORS as err:
            report.unresolved.append({"id": w.id, "title": w.title, "reason": f"lookup: {err}"})
            continue
        if isinstance(resolved, str):
            report.unresolved.append({"id": w.id, "title": w.title, "reason": resolved})
            continue
        record, how = resolved
        ident = int(record[api.id_field])
        if ident in have:
            if api is SONARR_API:
                _fill_empty(request, w, records.get(ident) or {}, report, dry_run)
            report.present.append(w.id)
            continue
        entry = {
            "id": w.id,
            "title": w.title,
            "found": f"{record.get('title')} ({record.get('year')})",
            api.report_id: ident,
            "matched_on": how,
        }
        if not dry_run:
            body = api.body(record, profile)
            if not search:
                body["addOptions"] = body["addOptions"] | {
                    k: False for k in ("searchForMovie", "searchForMissingEpisodes")
                    if k in body["addOptions"]
                }  # fmt: skip
            try:
                made = request("POST", f"/api/v3/{api.resource}", None, body)
            except _ERRORS as err:
                report.failed.append({"id": w.id, "title": w.title, "reason": str(err)})
                continue
            if isinstance(made, dict):
                records[ident] = made
        report.added.append(entry)
        have.add(ident)


def _fill_empty(
    request: Request, w: Wanted, record: Mapping[str, Any], report: InstanceReport, dry_run: bool
) -> None:
    """A carried show sonarr-livetv already has, but with nothing to search for. With no
    episodes at all (its first refresh after the add never happened: 17 series added on Nov 8
    2026 had none three weeks later), ask for a refresh. With episodes, none monitored and no
    files (the add's "monitor all" never reached them), monitor them all again: trim_seasons
    then unmonitors the seasons that can never air, and the daily search finds the rest. A
    series that is itself unmonitored is left alone."""
    series = record.get("id")
    if not isinstance(series, int) or not record.get("monitored", True):
        return
    try:
        episodes = request("GET", "/api/v3/episode", {"seriesId": str(series)}, None) or []
        entry = {"id": w.id, "title": str(record.get("title") or w.title)}
        if not episodes:
            if not dry_run:
                request("POST", "/api/v3/command", None,
                        {"name": "RefreshSeries", "seriesId": series})  # fmt: skip
            report.refreshed.append(entry)
        elif not any(e.get("monitored") or e.get("hasFile") for e in episodes):
            if not dry_run:
                request("POST", "/api/v3/seasonpass", None, {
                    "series": [{"id": series, "monitored": True}],
                    "monitoringOptions": {"monitor": "all"},
                })  # fmt: skip
            report.remonitored.append(entry)
    except _ERRORS as err:
        report.failed.append({"id": w.id, "title": w.title, "reason": f"filling: {err}"})


def _add_seasons(
    request: Request,
    w: Wanted,
    report: InstanceReport,
    dry_run: bool,
    profile: int,
    records: dict[int, Any],
    search: bool = True,
) -> None:
    """A show that is seasons of another series (overrides.yaml part_of): add the series if
    Sonarr hasn't got it, with nothing monitored and no search, then monitor and search just
    the missing seasons (only monitor them with search off). Already monitored: present."""
    assert w.part_of is not None
    tvdb, seasons = w.part_of
    record = records.get(tvdb)
    new = record is None
    try:
        if record is None:
            hits = [
                r
                for r in request("GET", "/api/v3/series/lookup", {"term": f"tvdb:{tvdb}"}, None)
                or []
                if isinstance(r, dict) and r.get("tvdbId") == tvdb
            ]
            if len(hits) != 1:
                report.unresolved.append({"id": w.id, "title": w.title,
                                          "reason": f"no TheTVDB series {tvdb}"})  # fmt: skip
                return
            record = hits[0]
    except _ERRORS as err:
        report.unresolved.append({"id": w.id, "title": w.title, "reason": f"lookup: {err}"})
        return
    monitored = {s.get("seasonNumber") for s in record.get("seasons", []) if s.get("monitored")}
    missing = list(seasons) if new else [s for s in seasons if s not in monitored]
    if not new and not missing and record.get("monitored"):
        report.present.append(w.id)
        return
    entry = {
        "id": w.id,
        "title": w.title,
        "found": f"{record.get('title')} ({record.get('year')}) seasons"
        f" {', '.join(map(str, seasons))}",
        "tvdb_id": tvdb,
        "matched_on": "part_of",
    }
    if not dry_run:
        try:
            if new:
                body = series_body(record, profile)
                body["addOptions"] = body["addOptions"] | {
                    "monitor": "none",
                    "searchForMissingEpisodes": False,
                }
                record = request("POST", "/api/v3/series", None, body)
            assert isinstance(record, dict)
            listed = {s.get("seasonNumber") for s in record.get("seasons", [])}
            record = record | {
                "monitored": True,
                "seasons": [
                    # A new series starts from nothing: Sonarr's own add marks every season.
                    s
                    | {
                        "monitored": (not new and bool(s.get("monitored")))
                        or s.get("seasonNumber") in seasons
                    }
                    for s in record.get("seasons", [])
                ]
                + [{"seasonNumber": s, "monitored": True} for s in seasons if s not in listed],
            }
            record = request("PUT", f"/api/v3/series/{record['id']}", None, record) or record
            for season in missing if search else []:
                command = {"name": "SeasonSearch", "seriesId": record["id"], "seasonNumber": season}
                request("POST", "/api/v3/command", None, command)
        except (*_ERRORS, AssertionError) as err:
            report.failed.append({"id": w.id, "title": w.title, "reason": str(err)})
            return
        records[tvdb] = record
    report.added.append(entry)


@dataclass(frozen=True)
class Airable:
    """What decides which seasons of a sonarr-livetv series can ever air (`trim_seasons`)."""

    last_day: date  # the last simulated day (channels.yaml year_range)
    # Title key -> carried show ids and first-aired years (carriage, plex_title, the mini):
    # a remake shares its title (DuckTales 1987 and 2017), so the year tells them apart.
    shows: Mapping[str, tuple[tuple[str, int | None], ...]]
    shifted: frozenset[str]  # show ids on moved dates somewhere: a pretend premiere, a US debut
    claimed: Mapping[str, frozenset[int]]  # series id -> seasons part_of/episodes_of need
    claimed_tvdb: Mapping[int, frozenset[int]]  # the same, by the series' TheTVDB id

    def show(self, keys: Iterable[str], year: int | None) -> str | None:
        """The carried show a series is: by title, then by year (within one). A lone show
        with no known year matches by title alone; otherwise none, never a guess."""
        for key in keys:
            found = self.shows.get(key, ())
            for slack in (0, 1):
                near = [i for i, y in found if y is not None and year and abs(y - year) <= slack]
                if near:
                    return near[0]
            if len(found) == 1 and (found[0][1] is None or not year):
                return found[0][0]
        return None


def airable(
    db: sqlite3.Connection, catalog: Catalog, extra: Iterable[Mapping[str, Any]] = ()
) -> Airable:
    effective = apply_overlay(catalog, store.head(db).overlay)
    years = {o.show: o.year for o in effective.overrides.shows if o.year}
    shows: dict[str, list[tuple[str, int | None]]] = {}

    def carried(title: str, ident: str, year: int | None) -> None:
        found = shows.setdefault(_key(title), [])
        if all(i != ident for i, _ in found):
            found.append((ident, years.get(ident) or _year_in(title) or year))

    shifted = {p.show for p in effective.synthetic.synthetic}
    for c in effective.carriage.carriage:
        if c.kind == "show":
            carried(c.title, c.show, None)
    for item in extra:  # the mini's /admin channels and its pretend premieres
        ident = str(item.get("id") or "")
        if ident and item.get("channels") and item.get("kind", "show") == "show":
            year = item.get("year") or item.get("first_year")
            carried(str(item.get("title") or ident), ident, year if isinstance(year, int) else None)
            if item.get("shifted"):
                shifted.add(ident)
    claimed: dict[str, set[int]] = {}
    claimed_tvdb: dict[int, set[int]] = {}
    for o in effective.overrides.shows:
        if o.plex_title:
            carried(o.plex_title, o.show, None)
        if o.us_debut:
            shifted.add(o.show)
        if o.part_of is not None:
            claimed.setdefault(o.part_of.show, set()).update(o.part_of.seasons)
            claimed_tvdb.setdefault(o.part_of.tvdb_id, set()).update(o.part_of.seasons)
        if o.episodes_of is not None:
            seasons = {int(e[1:].split("E")[0]) for e in o.episodes_of.episodes}
            claimed.setdefault(o.episodes_of.show, set()).update(seasons)
            if o.episodes_of.tvdb_id is not None:
                claimed_tvdb.setdefault(o.episodes_of.tvdb_id, set()).update(seasons)
    return Airable(
        date(effective.channels.year_range[1], 12, 31),
        {k: tuple(v) for k, v in shows.items()},
        frozenset(shifted),
        {k: frozenset(v) for k, v in claimed.items()},
        {k: frozenset(v) for k, v in claimed_tvdb.items()},
    )


def _queue(request: Request) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    page = 1
    while True:
        params = {"page": str(page), "pageSize": "500", "includeEpisode": "true"}
        got = request("GET", "/api/v3/queue", params, None)
        batch = (got or {}).get("records") or []
        records += batch
        if not batch or len(records) >= int((got or {}).get("totalRecords") or 0):
            return records
        page += 1


def _untouched(records: list[dict[str, Any]]) -> bool:
    """Whether a download has fetched nothing yet, by its queue records' size and sizeleft
    (False when either is missing)."""
    sizes = [(r.get("size"), r.get("sizeleft")) for r in records]
    return all(isinstance(s, (int, float)) and isinstance(left, (int, float)) and s > 0
               and left >= s for s, left in sizes)  # fmt: skip


def _cancel(request: Request, queue: list[dict[str, Any]], series: int, late: set[int]) -> int:
    """Cancel this series' unfinished downloads that hold only `late` seasons. One that has
    fetched nothing is removed from Deluge. Any other stays there, relabelled for the reaper
    (changeCategory), since the private trackers count removing a partly downloaded torrent
    as a hit-and-run (warnings on Nov 30 2026); Sonarr searches for nothing again."""
    downloads: dict[str, list[dict[str, Any]]] = {}
    for r in queue:
        if r.get("seriesId") == series:
            downloads.setdefault(str(r.get("downloadId") or r.get("id")), []).append(r)
    cancelled = 0
    for records in downloads.values():
        seasons = {r.get("seasonNumber", (r.get("episode") or {}).get("seasonNumber"))
                   for r in records}  # fmt: skip
        unfinished = all(r.get("trackedDownloadState") in (None, "downloading")
                         and r.get("status") != "completed" for r in records)  # fmt: skip
        if seasons <= late and unfinished:
            if _untouched(records):
                params = {"removeFromClient": "true", "blocklist": "false"}
            else:
                params = {"removeFromClient": "false", "blocklist": "false",
                          "skipRedownload": "true", "changeCategory": "true"}  # fmt: skip
            request("DELETE", f"/api/v3/queue/{records[0]['id']}", params, None)
            cancelled += 1
    return cancelled


def _carried_as(record: Mapping[str, Any], rules: Airable) -> str | None:
    """The carried show a sonarr-livetv series is, by its title or its folder's, and year."""
    folder = PurePosixPath(str(record.get("path") or "")).name
    keys = (
        [_key(str(record.get("title") or "")), _key(show_title(folder))]
        if folder
        else [_key(str(record.get("title") or ""))]
    )
    year = record.get("year")
    return rules.show(keys, year if isinstance(year, int) else None)


def unmonitor_encoded(
    db: sqlite3.Connection, request: Request, rules: Airable, report: InstanceReport,
    dry_run: bool,
) -> None:  # fmt: skip
    """Unmonitor the sonarr-livetv episodes the rig has encoded and whose download it then
    deleted (episodes.source_deleted_at: only files under the Live TV downloads are deleted,
    so these came from sonarr-livetv, numbered as it numbers them). Sonarr's "unmonitor
    deleted episodes" didn't: on Nov 29 2026 the 45 Gilligan's Island episodes normalize had
    deleted stayed monitored and wanted, and the daily search (search_missing) would fetch
    them again. Series some part_of or episodes_of show claims seasons of are left alone:
    their numbering is another show's."""
    done: dict[str, set[tuple[int, int]]] = {}
    for row in db.execute(
        "SELECT show_id, season, episode FROM episodes"
        " WHERE source_deleted_at IS NOT NULL AND media_path IS NOT NULL"
    ):
        done.setdefault(row["show_id"], set()).add((row["season"], row["episode"]))
    if not done:
        return
    try:
        listed = request("GET", "/api/v3/series", None, None) or []
    except _ERRORS as err:
        report.failed.append({"id": "episodes", "title": "", "reason": f"unmonitoring: {err}"})
        return
    for record in listed:
        ident = _carried_as(record, rules)
        if (
            ident is None
            or ident not in done
            or ident in rules.claimed
            or int(record.get("tvdbId") or 0) in rules.claimed_tvdb
        ):
            continue
        try:
            episodes = request("GET", "/api/v3/episode",
                               {"seriesId": str(record["id"])}, None) or []  # fmt: skip
            ids = [
                int(e["id"])
                for e in episodes
                if e.get("monitored")
                and (e.get("seasonNumber"), e.get("episodeNumber")) in done[ident]
            ]
            if not ids:
                continue
            if not dry_run:
                request("PUT", "/api/v3/episode/monitor", None,
                        {"episodeIds": ids, "monitored": False})  # fmt: skip
        except (*_ERRORS, AssertionError) as err:
            report.failed.append({"id": ident, "title": str(record.get("title")),
                                  "reason": f"unmonitoring: {err}"})  # fmt: skip
            continue
        report.unmonitored.append({"id": ident, "title": record.get("title"), "episodes": len(ids)})


def trim_seasons(request: Request, rules: Airable, report: InstanceReport, dry_run: bool) -> None:
    """Unmonitor the seasons of carried shows in sonarr-livetv that can never air: they
    began after the last simulated day and the show isn't on moved dates anywhere (a pretend
    premiere or a US debut could bring them into range). Seasons a part_of or episodes_of
    show needs are kept. Sonarr then adds no new seasons of that show either, and unfinished
    downloads holding only those seasons are cancelled (one that has fetched anything stays
    in Deluge: see _cancel). Series no channel carries are left
    alone. A season with no air dates is kept."""
    try:
        roots = sorted(
            str(r.get("path", "")).rstrip("/") or "/"
            for r in request("GET", "/api/v3/rootfolder", None, None) or []
        )
        if roots != [SONARR_ROOT]:
            report.error = report.error or f"{SONARR}'s root folders are {roots}: not trimming"
            return
        listed = request("GET", "/api/v3/series", None, None) or []
    except _ERRORS as err:
        report.error = report.error or f"{SONARR}: {err}"
        return
    last = rules.last_day.isoformat()
    queue: list[dict[str, Any]] | None = None
    for record in listed:
        ident = _carried_as(record, rules)
        if ident is None or ident in rules.shifted:
            continue
        keep = rules.claimed.get(ident, frozenset()) | rules.claimed_tvdb.get(
            int(record.get("tvdbId") or 0), frozenset()
        )
        watched = [
            x.get("seasonNumber")
            for x in record.get("seasons", [])
            if x.get("monitored") and x.get("seasonNumber") not in keep
        ]
        if not watched:
            continue
        try:
            episodes = request("GET", "/api/v3/episode",
                               {"seriesId": str(record["id"])}, None) or []  # fmt: skip
            began: dict[int, str] = {}
            for e in episodes:
                day, n = e.get("airDate"), e.get("seasonNumber")
                if day and isinstance(n, int):
                    began[n] = min(began.get(n, day), day)
            late = sorted(n for n in watched if isinstance(n, int) and began.get(n, "") > last)
            if not late:
                continue
            entry: dict[str, Any] = {"id": ident, "title": record.get("title"), "seasons": late}
            if not dry_run:
                body = record | {
                    "monitorNewItems": "none",
                    "seasons": [
                        x | {"monitored": False} if x.get("seasonNumber") in late else x
                        for x in record.get("seasons", [])
                    ],
                }
                request("PUT", f"/api/v3/series/{record['id']}", None, body)
                if queue is None:
                    queue = _queue(request)
                entry["cancelled"] = _cancel(request, queue, int(record["id"]), set(late))
        except (*_ERRORS, AssertionError) as err:
            report.failed.append({"id": ident, "title": str(record.get("title")),
                                  "reason": f"trimming seasons: {err}"})  # fmt: skip
            continue
        report.trimmed.append(entry)


def _imported(request: Request, download: str) -> list[str]:
    """The paths Sonarr imported from this download (its downloadFolderImported history)."""
    paths: list[str] = []
    page = 1
    while True:
        params = {"page": str(page), "pageSize": "500", "downloadId": download, "eventType": "3"}
        got = request("GET", "/api/v3/history", params, None) or {}
        batch = got.get("records") or []
        paths += [str((r.get("data") or {}).get("importedPath") or "") for r in batch]
        if not batch or page * 500 >= int(got.get("totalRecords") or 0):
            return [p for p in paths if p]
        page += 1


def release_imported(
    request: Request, livetv_tv: Path, report: InstanceReport, dry_run: bool
) -> None:
    """Take finished downloads out of sonarr-livetv's queue once every file Sonarr imported
    from them is gone from `livetv_tv` (its /tv): normalize encoded and deleted it. Packs
    with fewer files than the episodes they were grabbed for stay queued as importPending,
    and Sonarr imports a deleted episode again from the torrent (300 on Nov 11). The torrent
    stays in Deluge, relabelled for the reaper (changeCategory), and Sonarr searches for
    nothing again (skipRedownload). A download being imported, one nothing was imported from
    yet, and every download while `livetv_tv` is missing or empty are left alone."""
    try:
        if not livetv_tv.is_dir() or next(livetv_tv.iterdir(), None) is None:
            return
        downloads: dict[str, list[dict[str, Any]]] = {}
        for r in _queue(request):
            if r.get("downloadId"):
                downloads.setdefault(str(r["downloadId"]), []).append(r)
        for download, records in downloads.items():
            if not all(r.get("status") == "completed"
                       and r.get("trackedDownloadState") in ("importPending", "importBlocked")
                       for r in records):  # fmt: skip
                continue
            paths = _imported(request, download)
            if not paths or any(
                not p.startswith(SONARR_ROOT + "/")
                or (livetv_tv / PurePosixPath(p).relative_to(SONARR_ROOT)).exists()
                for p in paths
            ):
                continue
            if not dry_run:
                request("DELETE", f"/api/v3/queue/{records[0]['id']}",
                        {"removeFromClient": "false", "blocklist": "false",
                         "skipRedownload": "true", "changeCategory": "true"}, None)  # fmt: skip
            report.released.append({"title": records[0].get("title"), "imported": len(paths)})
    except _ERRORS as err:
        report.failed.append({"id": "queue", "title": "", "reason": f"releasing: {err}"})


def release(request: Request | None, livetv_tv: Path, dry_run: bool) -> InstanceReport:
    """release_imported on its own: `python -m retro_cable.ingest release`, which the rig runs
    right after normalize. Acquire runs before normalize, when the files Sonarr imported again
    since the last cycle are back, so it releases nothing; normalize deletes them, and Sonarr
    imports them again before the next cycle (120 episodes of 8 packs, every cycle, Nov 18).
    Right after normalize they are gone. Like acquire, it refuses an instance whose root
    folders aren't exactly /tv."""
    report = InstanceReport(SONARR)
    if request is None:
        report.error = f"set {SONARR_API.env}_URL and {SONARR_API.env}_KEY"
        return report
    try:
        roots = sorted(
            str(r.get("path", "")).rstrip("/") or "/"
            for r in request("GET", "/api/v3/rootfolder", None, None) or []
        )
    except _ERRORS as err:
        report.error = f"{SONARR}: {err}"
        return report
    if roots != [SONARR_ROOT]:
        report.error = f"{SONARR}'s root folders are {roots}: not releasing"
        return report
    release_imported(request, livetv_tv, report, dry_run)
    return report


# A batch a pass (the worker's passes are 6 hours apart). A restart runs a pass at once: one
# soon after the last batch searches nothing (Dec 6 2026: the startup search spent the whole
# day's IPTorrents budget in 12 minutes).
SEARCH_GAP = timedelta(hours=5)
# About 2.5 queries a season, 2 a movie: 4 passes x (10 seasons + 3 movies) is ~125 of the
# 200 IPTorrents (Live TV) queries a day, which leaves the RSS syncs ~50 (Dec 10 2026).
SEASONS_A_PASS, MOVIES_A_PASS = 10, 3
_NO_INDEXERS = re.compile(
    r"^(All (search-capable )?indexers are (temporarily )?unavailable|No indexers available)",
    re.I,
)
_FAILING = re.compile(r"^Indexers unavailable due to failures(?: for more than \d+ hours)?: (.+)$")


@dataclass(frozen=True)
class _Search:
    root: str
    source: str  # import_runs source: when it last searched


_SEARCH = {
    RADARR: _Search(RADARR_ROOT, "acquire-search-movies"),
    SONARR: _Search(SONARR_ROOT, "acquire-search-episodes"),
}


def _missing_seasons(request: Request) -> dict[str, str]:
    """sonarr-livetv's seasons with missing monitored episodes, not all of them in the queue
    (Sonarr's own missing search skips those too): "<seriesId>:<season>" -> "Title Sn"."""
    listed = request("GET", "/api/v3/series", None, None) or []
    titles = {int(r["id"]): str(r.get("title")) for r in listed}
    queued = {int(r["episodeId"]) for r in _queue(request) if r.get("episodeId")}
    open_: dict[tuple[int, int], bool] = {}
    page = 1
    while True:
        params = {"page": str(page), "pageSize": "1000", "monitored": "true"}
        got = request("GET", "/api/v3/wanted/missing", params, None) or {}
        batch = got.get("records") or []
        for e in batch:
            key = (int(e["seriesId"]), int(e["seasonNumber"]))
            open_[key] = open_.get(key, False) or int(e["id"]) not in queued
        if not batch or page * 1000 >= int(got.get("totalRecords") or 0):
            break
        page += 1
    return {f"{s}:{n}": f"{titles.get(s, s)} S{n}" for (s, n), o in sorted(open_.items()) if o}


def _missing_movies(request: Request) -> dict[str, str]:
    """radarr-livetv's monitored movies with no file that are out: "<movieId>" -> title."""
    movies = request("GET", "/api/v3/movie", None, None) or []
    return {
        str(m["id"]): str(m.get("title"))
        for m in sorted(movies, key=lambda m: int(m["id"]))
        if m.get("monitored") and not m.get("hasFile") and m.get("isAvailable", True)
    }


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


# The rotation: item ("<seriesId>:<season>" or "<movieId>") -> [misses, searched_at, scored].
# `misses` counts its searches in a row that grabbed nothing; `scored` is False until the next
# batch checks the instance's history for a grab since `searched_at`. Each batch's import_runs
# row keeps it in its stats, so the last row is the current state (no table of its own: the
# stacked branches number their migrations differently).
Rotation = dict[str, list[Any]]


def _rotation(db: sqlite3.Connection, source: str) -> Rotation:
    row = db.execute(
        "SELECT stats FROM import_runs WHERE source = ? ORDER BY id DESC LIMIT 1", (source,)
    ).fetchone()
    try:
        found = json.loads(row[0]).get("rotation") if row is not None else None
    except (ValueError, AttributeError):
        found = None
    return {str(k): list(v) for k, v in found.items()} if isinstance(found, dict) else {}


def _score(request: Request, instance: str, rotation: Rotation) -> None:
    """Mark the last batch's searches: a grab of that season or movie since it was searched
    zeroes its misses; none adds one."""
    pending = {item: _when(v[1]) for item, v in rotation.items() if not v[2]}
    if not pending:
        return
    params = {"date": min(pending.values()).strftime("%Y-%m-%dT%H:%M:%SZ"), "eventType": "1",
              "includeEpisode": "true"}  # fmt: skip
    grabs: list[tuple[str, datetime]] = []
    for r in request("GET", "/api/v3/history/since", params, None) or []:
        if instance == SONARR:
            season = (r.get("episode") or {}).get("seasonNumber")
            item = f"{r.get('seriesId')}:{season if season is not None else '*'}"
        else:
            item = str(r.get("movieId"))
        grabs.append((item, _when(str(r["date"]))))
    for item, at in pending.items():
        whole = item.split(":")[0] + ":*"  # a grab Sonarr gave no season
        hit = any(g in (item, whole) and when >= at for g, when in grabs)
        rotation[item][0] = 0 if hit else rotation[item][0] + 1
        rotation[item][2] = True


def search_missing(
    db: sqlite3.Connection, request: Request, report: InstanceReport, now: datetime, size: int
) -> None:
    """Ask the instance to search `size` of its missing seasons (sonarr-livetv) or movies
    (radarr-livetv) again, a batch at most every SEARCH_GAP. Radarr and Sonarr search a title
    once, when it is added, and their RSS sync only sees new posts, so a release that was
    missing then (or had no seeders, or came while every indexer was failing) is otherwise
    never found.

    It takes turns. Until Dec 10 2026 this was one MissingEpisodeSearch a day: ~800 queries to
    every indexer, and "IPTorrents (Live TV)", the one that finds things, stopped at its 200 a
    day after the same first 10-30 shows (Looney Tunes and NOVA alone took ~140); about 70 of
    105 shows never reached it. Now the seasons and movies never searched go first, then those
    whose last search grabbed something, then the rest by how many searches in a row grabbed
    nothing and how long ago: one that keeps finding nothing goes to the back."""
    search = _SEARCH[report.instance]
    if size <= 0:
        return
    last = db.execute(
        "SELECT MAX(started_at) FROM import_runs WHERE source = ?", (search.source,)
    ).fetchone()[0]
    if last is not None and now - datetime.fromisoformat(last) < SEARCH_GAP:
        return
    rotation = _rotation(db, search.source)
    try:
        roots = [str(r.get("path", "")).rstrip("/") or "/"
                 for r in request("GET", "/api/v3/rootfolder", None, None) or []]  # fmt: skip
        if roots != [search.root]:
            report.error = (
                report.error or f"{report.instance}'s root folders are {roots}: not searching"
            )
            return
        # The arrs back off from failing indexers; with none left a search finds nothing.
        health = [
            str(h.get("message", "")) for h in request("GET", "/api/v3/health", None, None) or []
        ]
        if any(_NO_INDEXERS.search(m) for m in health):
            return
        down = {n.strip() for m in health if (f := _FAILING.match(m)) for n in f[1].split(",")}
        if down:
            indexers = request("GET", "/api/v3/indexer", None, None) or []
            searching = {str(i.get("name")) for i in indexers if i.get("enableAutomaticSearch")}
            if searching <= down:
                return
        _score(request, report.instance, rotation)
        missing = (_missing_seasons if report.instance == SONARR else _missing_movies)(request)
        order = sorted(missing, key=lambda i: (*rotation.get(i, [0, ""])[:2],
                                               [int(n) for n in i.split(":")]))  # fmt: skip
        picked = order[:size]
        if not picked:
            return
        if report.instance == SONARR:
            for item in picked:
                series, season = map(int, item.split(":"))
                command = {"name": "SeasonSearch", "seriesId": series, "seasonNumber": season}
                request("POST", "/api/v3/command", None, command)
        else:
            request("POST", "/api/v3/command", None,
                    {"name": "MoviesSearch", "movieIds": [int(i) for i in picked]})  # fmt: skip
    except _ERRORS as err:
        report.failed.append({"id": "missing", "title": "", "reason": f"search: {err}"})
        return
    stamp = now.isoformat()
    labels = []
    for item in picked:
        misses = rotation.get(item, [0])[0]
        labels.append(missing[item] + (f" ({misses} empty)" if misses else ""))
        rotation[item] = [misses, stamp, False]
    # Found since, or no longer wanted: if it is missing again it starts afresh.
    kept = {item: v for item, v in rotation.items() if item in missing}
    db.execute(
        "INSERT INTO import_runs (source, started_at, finished_at, stats) VALUES (?, ?, ?, ?)",
        (search.source, stamp, stamp, json.dumps({"searched": labels, "rotation": kept})),
    )
    db.commit()
    report.searched_missing = True
    report.searched = labels


def acquire(
    db: sqlite3.Connection,
    catalog: Catalog,
    *,
    sonarr: Request | None,
    radarr: Request | None,
    dry_run: bool,
    extra: Iterable[Mapping[str, Any]] = (),
    now: datetime | None = None,
    livetv_tv: Path | None = None,
    search: bool = True,
    seasons: int = SEASONS_A_PASS,
    movies: int = MOVIES_A_PASS,
) -> AcquireReport:
    """Add every carried title with no files to sonarr-livetv or radarr-livetv (see the
    module docstring). An instance that is None is unset (RC_*_LIVETV_URL and _KEY).
    `livetv_tv` is where sonarr-livetv's /tv is mounted; without it no download is released.
    With `search` off (RC_ACQUIRE_SEARCH=off: the seedbox is full) titles are added and seasons
    monitored, but nothing is searched, so nothing new is grabbed. `seasons` and `movies` are
    how many missing ones a pass searches again (see search_missing)."""
    found, with_files, excluded = wanted(db, catalog, extra)
    report = AcquireReport(dry_run, with_files, excluded, InstanceReport(SONARR),
                           InstanceReport(RADARR), search)  # fmt: skip
    _add(SONARR_API, sonarr, [w for w in found if w.kind == "show"], report.shows, dry_run, search)
    _add(RADARR_API, radarr, [w for w in found if w.kind == "movie"], report.movies, dry_run,
         search)  # fmt: skip
    if sonarr is not None and report.shows.error is None:
        rules = airable(db, catalog, extra)
        trim_seasons(sonarr, rules, report.shows, dry_run)
        # Before the daily search below, which would fetch them again.
        unmonitor_encoded(db, sonarr, rules, report.shows, dry_run)
    if sonarr is not None and report.shows.error is None and livetv_tv is not None:
        release_imported(sonarr, livetv_tv, report.shows, dry_run)
    for request, instance, size in ((sonarr, report.shows, seasons),
                                    (radarr, report.movies, movies)):  # fmt: skip
        if (
            request is not None
            and instance.error is None
            and now is not None
            and not dry_run
            and search
        ):
            search_missing(db, request, instance, now, size)
    return report
