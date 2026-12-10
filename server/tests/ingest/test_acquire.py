"""`ingest acquire`: ask sonarr-livetv and radarr-livetv for carried titles with no files (M4).

Everything here talks to fakes; no test touches the network.
"""

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from retro_cable.catalog import load_catalog
from retro_cable.db import connect, migrate
from retro_cable.ingest import cli
from retro_cable.ingest.acquire import Wanted, acquire, release, wanted
from tests.conftest import MakeCatalog


class FakeArr:
    """A Sonarr or Radarr v3 API: canned GETs, and POSTs recorded (and echoed with an id)."""

    def __init__(
        self,
        kind: str,
        *,
        roots: list[str] | None = None,
        profiles: list[dict[str, Any]] | None = None,
        existing: list[dict[str, Any]] | None = None,
        lookups: Mapping[str, Any] | None = None,
        fail_post: bool = False,
        episodes: Mapping[int, list[dict[str, Any]]] | None = None,
        queue: list[dict[str, Any]] | None = None,
        history: Mapping[str, list[str]] | None = None,
    ) -> None:
        self.kind = kind
        self.roots = roots if roots is not None else (["/tv"] if kind == "series" else ["/movies"])
        self.profiles = profiles if profiles is not None else [
            {"id": 1, "name": "Any"}, {"id": 9, "name": "LiveTV SD"},
        ]  # fmt: skip
        self.existing = existing or []
        self.lookups = dict(lookups or {})
        self.fail_post = fail_post
        self.calls: list[tuple[str, str, dict[str, str]]] = []
        self.posted: list[dict[str, Any]] = []
        self.put: list[dict[str, Any]] = []
        self.commands: list[dict[str, Any]] = []
        self.episodes = dict(episodes or {})  # series id -> its episodes
        self.queue = list(queue or [])
        self.history = dict(history or {})  # download id -> the paths imported from it
        self.deleted: list[tuple[str, dict[str, str]]] = []
        self.health: list[dict[str, Any]] = []
        self.missing: list[dict[str, Any]] = []  # wanted/missing episode records
        self.grabbed: list[dict[str, Any]] = []  # history/since grabs: date, seriesId/movieId

    def __call__(
        self, method: str, path: str, params: Mapping[str, str] | None = None, body: Any = None
    ) -> Any:
        q = dict(params or {})
        self.calls.append((method, path, q))
        if method == "POST" and path == "/api/v3/command":
            self.commands.append(body)
            return {**body, "id": 1}
        if method == "PUT":
            self.put.append(body)
            return body
        if method == "DELETE":
            self.deleted.append((path, q))
            return None
        if method == "POST":
            if self.fail_post:
                raise OSError("HTTP Error 400: Bad Request")
            self.posted.append(body)
            return {**body, "id": 100 + len(self.posted)}
        if path == "/api/v3/rootfolder":
            return [{"id": n, "path": p} for n, p in enumerate(self.roots, 1)]
        if path == "/api/v3/qualityprofile":
            return self.profiles
        if path == f"/api/v3/{self.kind}":
            return self.existing
        if path == "/api/v3/health":
            return self.health
        if path == "/api/v3/indexer":
            return [{"name": n, "enableAutomaticSearch": True} for n in ("Bitmagnet", "IPT")]
        if path == "/api/v3/episode":
            return self.episodes.get(int(q["seriesId"]), [])
        if path == "/api/v3/queue":
            page, size = int(q.get("page", "1")), int(q.get("pageSize", "10"))
            return {"totalRecords": len(self.queue),
                    "records": self.queue[(page - 1) * size : page * size]}  # fmt: skip
        if path == "/api/v3/wanted/missing":
            assert q.get("monitored") == "true"
            page, size = int(q.get("page", "1")), int(q.get("pageSize", "10"))
            return {"totalRecords": len(self.missing),
                    "records": self.missing[(page - 1) * size : page * size]}  # fmt: skip
        if path == "/api/v3/history/since":
            assert q.get("eventType") == "1", "grabs only"
            return [g for g in self.grabbed if g["date"] >= q["date"]]
        if path == "/api/v3/history":
            assert q.get("eventType") == "3", "imports only"
            imported = self.history.get(q["downloadId"], [])
            return {"totalRecords": len(imported), "records": [
                {"eventType": "downloadFolderImported", "downloadId": q["downloadId"],
                 "data": {"importedPath": p}} for p in imported]}  # fmt: skip
        if path == "/api/v3/series/lookup":
            return self.lookups.get(q["term"], [])
        if path == "/api/v3/movie/lookup":
            return self.lookups.get(q["term"], [])
        if path == "/api/v3/movie/lookup/tmdb":
            found = self.lookups.get(f"tmdb:{q['tmdbId']}")
            if found is None:
                raise OSError("HTTP Error 404: Not Found")
            return found
        raise AssertionError(f"unexpected {method} {path}")

    @property
    def gets(self) -> list[str]:
        return [path for method, path, _ in self.calls if method == "GET"]


def series(
    title: str, year: int, tvdb: int, tmdb: int = 0, seasons: dict[int, bool] | None = None
) -> dict[str, Any]:
    return {"title": title, "year": year, "tvdbId": tvdb, "tmdbId": tmdb,
            "titleSlug": title.lower().replace(" ", "-"), "images": [],
            "seasons": [{"seasonNumber": n, "monitored": m} for n, m in (seasons or {}).items()]}  # fmt: skip


def movie(title: str, year: int, tmdb: int) -> dict[str, Any]:
    return {"title": title, "year": year, "tmdbId": tmdb, "titleSlug": f"{tmdb}", "images": []}


@pytest.fixture
def library(db: sqlite3.Connection, tmp_path: Path) -> sqlite3.Connection:
    """The carried titles of the test catalog, as the rig's database knows them:
    - the-simpsons: files on the Plex tree;
    - dexters-laboratory: no files, but a converted episode whose download was deleted;
    - x-men: no files, year known (1992); gravity-falls: no files, TMDB id known;
    - dragon-ball-z: no files, year from overrides.yaml's plex_title `Dragon Ball Z (1989)`;
    - halloweentown (a movie): no file, year 1998."""
    db.executemany(
        "INSERT INTO shows (id, title, year, tmdb_id) VALUES (?, ?, ?, ?)",
        [("the-simpsons", "The Simpsons", 1989, None),
         ("dexters-laboratory", "Dexter's Laboratory", 1996, None),
         ("x-men", "X-Men", 1992, None),
         ("gravity-falls", "Gravity Falls", None, 40075)],
    )  # fmt: skip
    db.execute(
        "INSERT INTO episodes (show_id, season, episode, file_path)"
        " VALUES ('the-simpsons', 1, 1, '/sources/tv/The Simpsons/S01E01.mkv')"
    )
    db.execute(
        "INSERT INTO episodes (show_id, season, episode, media_path, media_seconds,"
        " source_deleted_at) VALUES ('dexters-laboratory', 1, 1, 'tv/d/s01/d-s01e01.mp4', 1300,"
        " '2026-11-07T00:00:00+00:00')"
    )
    db.execute(
        "INSERT INTO movies (id, title, year) VALUES ('halloweentown', 'Halloweentown', 1998)"
    )
    return db


def test_wanted_is_what_a_channel_carries_with_no_file_and_no_encode(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    catalog = load_catalog(make_catalog())
    found, with_files, excluded = wanted(library, catalog)
    assert found == [
        Wanted("dragon-ball-z", "Dragon Ball Z", "show", 1989, titles=("Dragon Ball Z (1989)",)),
        Wanted("gravity-falls", "Gravity Falls", "show", None, tmdb_id=40075),
        Wanted("halloweentown", "Halloweentown", "movie", 1998),
        Wanted("x-men", "X-Men", "show", 1992),
    ]
    assert with_files == 2  # the-simpsons, and dexters-laboratory's kept encode
    assert excluded == []


def test_wanted_skips_excluded_titles_and_adds_the_minis_admin_channels(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    overrides = "shows:\n  - { show: x-men, exclude: true }\n"
    catalog = load_catalog(make_catalog(overrides=overrides))
    mini = [
        {"id": "johnny-bravo", "title": "Johnny Bravo", "kind": "show", "first_year": 1997,
         "episodes": 0, "channels": [{"id": "custom-toons"}]},
        {"id": "on-the-mini", "title": "On the Mini", "kind": "show", "first_year": 1995,
         "episodes": 12, "channels": [{"id": "custom-toons"}]},  # files the mini knows
        {"id": "uncarried", "title": "Uncarried", "kind": "show", "episodes": 0, "channels": []},
    ]  # fmt: skip
    found, _, excluded = wanted(library, catalog, mini)
    ids = [w.id for w in found]
    assert "x-men" not in ids and excluded == ["x-men"]
    assert Wanted("johnny-bravo", "Johnny Bravo", "show", 1997) in found
    assert "on-the-mini" not in ids and "uncarried" not in ids


def _run(
    db: sqlite3.Connection,
    make_catalog: MakeCatalog,
    sonarr: FakeArr | None,
    radarr: FakeArr | None,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    report = acquire(db, load_catalog(make_catalog()), sonarr=sonarr, radarr=radarr,
                     dry_run=dry_run)  # fmt: skip
    out: dict[str, Any] = asdict(report)
    return out


SONARR_LOOKUPS = {
    "X-Men": [series("X-Men", 1992, 76115), series("X-Men: Evolution", 2000, 70582),
              series("X-Men", 2011, 248470)],
    "tmdb:40075": [series("Gravity Falls", 2012, 259972, 40075)],
    "Dragon Ball Z": [series("Dragon Ball Z", 1989, 81472)],
}  # fmt: skip
RADARR_LOOKUPS = {
    "Halloweentown": [movie("Halloweentown", 1998, 10719), movie("Halloweentown II", 2001, 10720)],
}


def test_adds_series_and_movies_with_the_live_tv_settings(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS)
    radarr = FakeArr("movie", lookups=RADARR_LOOKUPS)
    out = _run(library, make_catalog, sonarr, radarr)

    assert [(a["id"], a["tvdb_id"], a["matched_on"]) for a in out["shows"]["added"]] == [
        ("dragon-ball-z", 81472, "title+year"),
        ("gravity-falls", 259972, "tmdb"),
        ("x-men", 76115, "title+year"),
    ]
    assert out["shows"]["unresolved"] == []
    for body in sonarr.posted:
        assert body["rootFolderPath"] == "/tv"
        assert body["qualityProfileId"] == 9, "the profile is found by name, not id"
        assert body["monitored"] is True and body["seasonFolder"] is True
        assert body["addOptions"] == {"monitor": "all", "searchForMissingEpisodes": True,
                                      "searchForCutoffUnmetEpisodes": False}  # fmt: skip
    assert [b["tvdbId"] for b in sonarr.posted] == [81472, 259972, 76115]
    assert ("POST", "/api/v3/series", {}) in sonarr.calls

    assert [(a["id"], a["tmdb_id"]) for a in out["movies"]["added"]] == [("halloweentown", 10719)]
    (body,) = radarr.posted
    assert body["rootFolderPath"] == "/movies" and body["qualityProfileId"] == 9
    assert body["monitored"] is True
    assert body["addOptions"] == {"searchForMovie": True, "monitor": "movieOnly"}
    assert out["with_files"] == 2 and out["dry_run"] is False


def test_a_dry_run_posts_nothing(library: sqlite3.Connection, make_catalog: MakeCatalog) -> None:
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS)
    radarr = FakeArr("movie", lookups=RADARR_LOOKUPS)
    out = _run(library, make_catalog, sonarr, radarr, dry_run=True)
    assert all(method == "GET" for method, _, _ in sonarr.calls + radarr.calls)
    assert [a["title"] for a in out["shows"]["added"]] == [
        "Dragon Ball Z",
        "Gravity Falls",
        "X-Men",
    ]
    assert [a["title"] for a in out["movies"]["added"]] == ["Halloweentown"]
    assert out["dry_run"] is True


def test_titles_already_in_the_instance_are_skipped(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS,
                     existing=[{"id": 4, "title": "X-Men", "tvdbId": 76115, "tmdbId": 0}])  # fmt: skip
    radarr = FakeArr("movie", lookups=RADARR_LOOKUPS,
                     existing=[{"id": 2, "title": "Halloweentown", "tmdbId": 10719}])  # fmt: skip
    out = _run(library, make_catalog, sonarr, radarr)
    assert out["shows"]["present"] == ["x-men"]
    assert out["movies"]["present"] == ["halloweentown"] and radarr.posted == []
    assert [b["tvdbId"] for b in sonarr.posted] == [81472, 259972]

    # And a second run adds nothing: the first one's additions are there now.
    sonarr.existing += [{**b, "id": 7} for b in sonarr.posted]
    sonarr.posted.clear()
    again = _run(library, make_catalog, sonarr, radarr)
    assert sonarr.posted == [] and again["shows"]["added"] == []
    assert sorted(again["shows"]["present"]) == ["dragon-ball-z", "gravity-falls", "x-men"]


def test_without_a_first_aired_year_a_title_is_never_guessed(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """Dragon Ball Z without its plex_title: the lookup has one exact title, but no year to
    check it against, so it is reported, not added."""
    catalog = load_catalog(make_catalog(overrides="shows: []\n"))
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS)
    report = acquire(library, catalog, sonarr=sonarr, radarr=None, dry_run=False)
    assert [u for u in report.shows.unresolved if u["id"] == "dragon-ball-z"] == [
        {"id": "dragon-ball-z", "title": "Dragon Ball Z", "reason": "no first-aired year known"}
    ]
    assert 81472 not in [b["tvdbId"] for b in sonarr.posted]


def test_a_show_that_may_be_on_the_nas_under_another_folder_name_is_not_requested(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """The NAS's `Justice League (Unlimited)` folder matches no carried title, so it is stored
    as an uncarried show; carried `justice-league` then looks file-less. Downloading it again
    would duplicate the NAS: it is reported instead, until a plex_title override matches it."""
    library.execute(
        "INSERT INTO shows (id, title) VALUES ('x-men-tas', 'X-Men (The Animated Series)')"
    )
    library.execute(
        "INSERT INTO episodes (show_id, season, episode, file_path)"
        " VALUES ('x-men-tas', 1, 1, '/sources/tv/X-Men (The Animated Series)/S01E01.mkv')"
    )
    library.execute("INSERT INTO shows (id, title) VALUES ('x-mental', 'X-Mental')")  # not it
    library.execute(
        "INSERT INTO episodes (show_id, season, episode, file_path)"
        " VALUES ('x-mental', 1, 1, '/sources/tv/X-Mental/S01E01.mkv')"
    )
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS)
    out = _run(library, make_catalog, sonarr, None)
    assert {
        "id": "x-men",
        "title": "X-Men",
        "reason": "may be on the NAS already as 'X-Men (The Animated Series)': give it a"
        " plex_title in overrides.yaml, or add it to sonarr-livetv by hand",
    } in out["shows"]["unresolved"]
    assert 76115 not in [b["tvdbId"] for b in sonarr.posted]
    assert ("X-Men", 1992) not in [(c[2].get("term"), 1992) for c in sonarr.calls]


@pytest.mark.parametrize(
    ("folder", "held"),
    [
        ("X-Men (The Animated Series)", True),
        ("X-Men 1992", True),  # `Bluey 2018`
        ("X-Men [DVD]", True),
        ("X-Men Evolution", False),  # `House Of The Dragon` is not House
        ("X-Men Evolution (2000)", False),  # `Digimon Beatbreak (2025)` is not Digimon
    ],
)
def test_only_a_qualified_folder_name_holds_a_show_back(
    library: sqlite3.Connection, make_catalog: MakeCatalog, folder: str, held: bool
) -> None:
    """A longer title is another show (House Of The Dragon, Malcolm in the Middle Life's Still
    Unfair); only the same title plus a qualifier in brackets or a year is held back."""
    library.execute("INSERT INTO shows (id, title) VALUES ('nas', ?)", (folder,))
    library.execute(
        "INSERT INTO episodes (show_id, season, episode, file_path)"
        " VALUES ('nas', 1, 1, '/sources/tv/nas/S01E01.mkv')"
    )
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS)
    out = _run(library, make_catalog, sonarr, None)
    assert (76115 in [b["tvdbId"] for b in sonarr.posted]) is not held
    assert ("x-men" in [u["id"] for u in out["shows"]["unresolved"]]) is held


@pytest.mark.parametrize(
    ("lookup", "reason"),
    [
        ([], "no exact match for X-Men (1992)"),
        ([series("X-Men: The Animated Series", 1992, 1)], "no exact match for X-Men (1992)"),
        ([series("X-Men", 1992, 1), series("X Men", 1992, 2)], "2 exact matches for X-Men (1992)"),
        ([series("X-Men", 2011, 248470)], "no exact match for X-Men (1992)"),
    ],
)
def test_a_title_lookup_must_be_exact_and_unambiguous(
    library: sqlite3.Connection, make_catalog: MakeCatalog, lookup: list[Any], reason: str
) -> None:
    sonarr = FakeArr("series", lookups={**SONARR_LOOKUPS, "X-Men": lookup})
    out = _run(library, make_catalog, sonarr, None)
    assert {"id": "x-men", "title": "X-Men", "reason": reason} in out["shows"]["unresolved"]
    assert 76115 not in [b["tvdbId"] for b in sonarr.posted]


def test_a_year_in_the_instances_title_still_matches(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """TheTVDB names remakes `X-Men (1992)`; that is still an exact title."""
    sonarr = FakeArr("series", lookups={**SONARR_LOOKUPS, "X-Men": [
        series("X-Men (1992)", 1992, 76115), series("X-Men (2011)", 2011, 248470)]})  # fmt: skip
    out = _run(library, make_catalog, sonarr, None)
    assert ("x-men", 76115) in [(a["id"], a["tvdb_id"]) for a in out["shows"]["added"]]


@pytest.mark.parametrize(
    "roots",
    [["/data/tv"], ["/tv", "/data/tv"], [], ["/movies"]],
)
def test_refuses_an_instance_whose_root_folders_are_not_exactly_live_tvs(
    library: sqlite3.Connection, make_catalog: MakeCatalog, roots: list[str]
) -> None:
    """The Plex instances have other roots: pointing acquire at one adds nothing."""
    sonarr = FakeArr("series", roots=roots, lookups=SONARR_LOOKUPS)
    radarr = FakeArr("movie", roots=["/tv"], lookups=RADARR_LOOKUPS)
    out = _run(library, make_catalog, sonarr, radarr)
    assert sonarr.posted == [] and radarr.posted == []
    assert "root folders" in out["shows"]["error"] and "/tv" in out["shows"]["error"]
    assert "root folders" in out["movies"]["error"]
    assert sonarr.gets == ["/api/v3/rootfolder"], "nothing else is asked of it"


def test_a_trailing_slash_on_the_root_folder_is_fine(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    sonarr = FakeArr("series", roots=["/tv/"], lookups=SONARR_LOOKUPS)
    out = _run(library, make_catalog, sonarr, None)
    assert out["shows"]["error"] is None and len(sonarr.posted) == 3


def test_refuses_without_the_live_tv_profile(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    sonarr = FakeArr("series", profiles=[{"id": 7, "name": "HD-1080p"}], lookups=SONARR_LOOKUPS)
    out = _run(library, make_catalog, sonarr, None)
    assert sonarr.posted == []
    assert out["shows"]["error"] == "sonarr-livetv has no quality profile named 'LiveTV SD'"


def test_unconfigured_or_failing_instances_are_reported(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    out = _run(library, make_catalog, None, FakeArr("movie", lookups=RADARR_LOOKUPS,
                                                    fail_post=True))  # fmt: skip
    assert out["shows"]["error"] == "set RC_SONARR_LIVETV_URL and RC_SONARR_LIVETV_KEY"
    assert out["movies"]["failed"] == [
        {"id": "halloweentown", "title": "Halloweentown", "reason": "HTTP Error 400: Bad Request"}
    ]


def test_nothing_wanted_means_nothing_added(
    db: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """Nothing is added and Radarr isn't asked anything; sonarr-livetv is only read, for
    seasons that can never air (trim_seasons, which here finds none)."""
    carriage = "carriage:\n  - { show: the-simpsons, title: The Simpsons, channel: ktvu, from: 1990-01-01 }\n"
    catalog = load_catalog(make_catalog(carriage=carriage, templates="templates: []\n",
                                        synthetic="synthetic: []\n", overrides="shows: []\n"))  # fmt: skip
    db.execute("INSERT INTO shows (id, title) VALUES ('the-simpsons', 'The Simpsons')")
    db.execute("INSERT INTO episodes (show_id, season, episode, file_path)"
               " VALUES ('the-simpsons', 1, 1, '/x.mkv')")  # fmt: skip
    sonarr, radarr = FakeArr("series"), FakeArr("movie")
    report = acquire(db, catalog, sonarr=sonarr, radarr=radarr, dry_run=False)
    assert radarr.calls == []
    assert {m for m, _, _ in sonarr.calls} == {"GET"}
    assert sonarr.posted == sonarr.put == [] and sonarr.deleted == []
    report = acquire(db, catalog, sonarr=None, radarr=None, dry_run=False)
    assert report.shows.error is None and report.movies.error is None, "nothing to ask for"


# --- the lineup's TMDB ids and years (overrides.yaml, the admin overlay, the mini) --------

LINEUP_OVERRIDES = """
shows:
  - { show: x-men, tmdb_id: "tv:4500", year: 1992 }
  - { show: dragon-ball-z, plex_title: "Dragon Ball Z (1989)", year: 1989 }
  - { show: halloweentown, tmdb_id: "movie:10719" }
  - { show: gravity-falls, tmdb_id: "movie:5" }
"""


def test_wanted_takes_the_lineups_tmdb_id_and_year_from_overrides(
    db: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """Nothing in the database: the catalog's ids and years are all acquire has. A TMDB id of
    the other kind (a show with a movie id) is not used."""
    catalog = load_catalog(make_catalog(overrides=LINEUP_OVERRIDES))
    found, _, _ = wanted(db, catalog)
    by_id = {w.id: w for w in found}
    assert (by_id["x-men"].tmdb_id, by_id["x-men"].year) == (4500, 1992)
    assert by_id["halloweentown"].tmdb_id == 10719
    assert by_id["gravity-falls"].tmdb_id is None
    assert by_id["dragon-ball-z"].year == 1989


def test_the_catalogs_tmdb_id_wins_over_the_databases(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    overrides = 'shows:\n  - { show: gravity-falls, tmdb_id: "tv:999", year: 2012 }\n'
    found, _, _ = wanted(library, load_catalog(make_catalog(overrides=overrides)))
    gravity = next(w for w in found if w.id == "gravity-falls")
    assert (gravity.tmdb_id, gravity.year) == (999, 2012)


def test_lineup_ids_resolve_by_tmdb_then_fall_back_to_title_and_year(
    db: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    catalog = load_catalog(make_catalog(overrides=LINEUP_OVERRIDES))
    sonarr = FakeArr("series", lookups={
        "tmdb:4500": [series("X-Men", 1992, 76115, 4500)],
        # gravity-falls has no usable id and no year: unresolved, never guessed
        "Dragon Ball Z": [series("Dragon Ball Z", 1989, 81472)],
    })  # fmt: skip
    radarr = FakeArr("movie", lookups={"tmdb:10719": movie("Halloweentown", 1998, 10719)})
    report = acquire(db, catalog, sonarr=sonarr, radarr=radarr, dry_run=True)
    assert [(a["id"], a["matched_on"]) for a in report.shows.added] == [
        ("dragon-ball-z", "title+year"),
        ("x-men", "tmdb"),
    ]
    assert {
        "id": "gravity-falls",
        "title": "Gravity Falls",
        "reason": "no first-aired year known",
    } in report.shows.unresolved
    assert [(a["id"], a["matched_on"]) for a in report.movies.added] == [("halloweentown", "tmdb")]
    assert ("GET", "/api/v3/series/lookup", {"term": "tmdb:4500"}) in sonarr.calls
    assert ("GET", "/api/v3/movie/lookup/tmdb", {"tmdbId": "10719"}) in radarr.calls


def test_an_unknown_tmdb_id_falls_back_to_the_lineups_year(
    db: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    catalog = load_catalog(make_catalog(overrides=LINEUP_OVERRIDES))
    sonarr = FakeArr("series", lookups={"X-Men": [series("X-Men", 1992, 76115)]})
    report = acquire(db, catalog, sonarr=sonarr, radarr=None, dry_run=True)
    assert ("x-men", "title+year") in [(a["id"], a["matched_on"]) for a in report.shows.added]


def test_the_minis_library_items_bring_their_lineup_ids(
    db: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """Shows the channel builder placed on the mini, with nothing on disk anywhere: the
    mini's /api/admin/library lists them with the lineup's TMDB id and year."""
    catalog = load_catalog(make_catalog(overrides="shows: []\n"))
    mini: list[dict[str, Any]] = [
        {"id": "psych", "title": "Psych", "kind": "show", "first_year": None, "year": 2006,
         "tmdb_id": "tv:1447", "episodes": 0, "channels": [{"id": "custom-tv"}]},
        {"id": "snow-day", "title": "Snow Day", "kind": "movie", "first_year": None,
         "year": 2000, "tmdb_id": "movie:10561", "episodes": 0,
         "channels": [{"id": "custom-movies"}]},
        {"id": "odd", "title": "Odd", "kind": "show", "tmdb_id": "tv:x", "year": "1999",
         "episodes": 0, "channels": [{"id": "custom-tv"}]},
    ]  # fmt: skip
    found, _, _ = wanted(db, catalog, mini)
    by_id = {w.id: w for w in found}
    assert (by_id["psych"].tmdb_id, by_id["psych"].year) == (1447, 2006)
    assert (by_id["snow-day"].tmdb_id, by_id["snow-day"].year) == (10561, 2000)
    assert (by_id["odd"].tmdb_id, by_id["odd"].year) == (None, None)


# --- the CLI and the HTTP helper ---------------------------------------------------------


def test_acquire_cli_prints_a_json_summary_and_never_the_keys(
    tmp_path: Path,
    make_catalog: MakeCatalog,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fakes = {"http://sonarr:8990": FakeArr("series", lookups=SONARR_LOOKUPS),
             "http://radarr:7879": FakeArr("movie", lookups=RADARR_LOOKUPS)}  # fmt: skip
    seen_keys: list[str] = []

    def make(base_url: str, headers: Mapping[str, str], timeout: float = 30) -> FakeArr:
        seen_keys.append(headers["X-Api-Key"])
        return fakes[base_url]

    monkeypatch.setattr(cli, "json_request", make)
    monkeypatch.delenv("RC_PRIORITY_URL", raising=False)
    monkeypatch.setenv("RC_SONARR_LIVETV_URL", "http://sonarr:8990")
    monkeypatch.setenv("RC_SONARR_LIVETV_KEY", "sonarr-secret-key")
    monkeypatch.setenv("RC_RADARR_LIVETV_URL", "http://radarr:7879")
    monkeypatch.setenv("RC_RADARR_LIVETV_KEY", "radarr-secret-key")
    db = tmp_path / "rig.db"
    conn = connect(db)
    migrate(conn)
    conn.execute("INSERT INTO shows (id, title, year) VALUES ('x-men', 'X-Men', 1992)")
    conn.execute("INSERT INTO movies (id, title, year) VALUES ('halloweentown', 'H', 1998)")
    conn.close()

    tv = tmp_path / "livetv-tv"
    (tv / "Show (1999)").mkdir(parents=True)
    args = ["acquire", "--db", str(db), "--catalog", str(make_catalog()), "--dry-run",
            "--livetv-tv", str(tv)]  # fmt: skip
    assert cli.main(args) == 0
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out["dry_run"] is True
    assert "X-Men" in [a["title"] for a in out["shows"]["added"]]
    assert out["shows"]["released"] == [] and "/api/v3/queue" in fakes["http://sonarr:8990"].gets
    assert all(m == "GET" for f in fakes.values() for m, _, _ in f.calls)
    assert sorted(seen_keys) == ["radarr-secret-key", "sonarr-secret-key"]
    assert "secret" not in captured.out + captured.err


def test_acquire_cli_fails_when_an_instance_refuses(
    tmp_path: Path,
    make_catalog: MakeCatalog,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name in ("SONARR", "RADARR"):
        monkeypatch.delenv(f"RC_{name}_LIVETV_URL", raising=False)
        monkeypatch.delenv(f"RC_{name}_LIVETV_KEY", raising=False)
    monkeypatch.delenv("RC_PRIORITY_URL", raising=False)
    args = ["acquire", "--db", str(tmp_path / "rig.db"), "--catalog", str(make_catalog())]
    assert cli.main(args) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["shows"]["error"].startswith("set RC_SONARR_LIVETV_URL")


def test_json_request_sends_the_key_in_a_header_and_json_bodies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import urllib.request

    from retro_cable.ingest.http import json_request

    sent: list[urllib.request.Request] = []

    def urlopen(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        sent.append(request)
        return io.BytesIO(b'{"ok": true}')

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    request = json_request("http://sonarr:8990/", {"X-Api-Key": "k3y"})
    assert request("GET", "/api/v3/series/lookup", {"term": "tmdb:1396"}, None) == {"ok": True}
    assert request("POST", "/api/v3/series", None, {"title": "X"}) == {"ok": True}
    get, post = sent
    assert get.full_url == "http://sonarr:8990/api/v3/series/lookup?term=tmdb%3A1396"
    assert get.get_method() == "GET" and get.data is None
    assert post.get_method() == "POST" and isinstance(post.data, bytes)
    assert json.loads(post.data) == {"title": "X"}
    assert post.get_header("Content-type") == "application/json"
    assert all(r.get_header("X-api-key") == "k3y" for r in sent)
    assert "k3y" not in repr(request) and all("k3y" not in r.full_url for r in sent)


def test_a_tmdb_lookup_answered_by_a_tvdb_id_is_not_a_match(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """Sonarr answers `tmdb:125211` it can't map with the series whose TheTVDB id is 125211
    (Hello Kitty and Friends for Lupin the 3rd Part II, Nov 8 2026). Only a result that
    carries the same TMDB id counts."""
    collision = {"tmdb:40075": [series("Hello Kitty and Friends", 1989, 40075, 0)]}
    sonarr = FakeArr("series", lookups={**SONARR_LOOKUPS, **collision})
    out = _run(library, make_catalog, sonarr, None)
    assert 40075 not in [b["tvdbId"] for b in sonarr.posted]
    assert {
        "id": "gravity-falls",
        "title": "Gravity Falls",
        "reason": "no first-aired year known",
    } in out["shows"]["unresolved"]


JLU = (
    "shows:\n  - { show: x-men, year: 2004,"
    " part_of: { show: justice-league, tvdb_id: 76320, seasons: [3, 4] } }\n"
)
# A lookup marks every season monitored; a new series must keep only the asked-for ones.
JL = series("Justice League", 2001, 76320, 1618, {1: True, 2: True, 3: True, 4: True})


def _part(
    library: sqlite3.Connection, make_catalog: MakeCatalog, sonarr: FakeArr, **kw: Any
) -> dict[str, Any]:
    catalog = load_catalog(make_catalog(overrides=JLU))
    out: dict[str, Any] = asdict(acquire(library, catalog, sonarr=sonarr, radarr=None, **kw))
    return out


def test_seasons_of_a_series_are_asked_for_by_season(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """overrides.yaml `part_of`: X-Men here stands for Justice League Unlimited, which
    TheTVDB files as Justice League seasons 3-4. The series is added with nothing monitored
    and no search, then just those seasons are monitored and searched."""
    sonarr = FakeArr("series", lookups={**SONARR_LOOKUPS, "tvdb:76320": [JL]})
    out = _part(library, make_catalog, sonarr, dry_run=False)
    added = next(a for a in out["shows"]["added"] if a["id"] == "x-men")
    assert (added["tvdb_id"], added["matched_on"]) == (76320, "part_of")
    assert added["found"] == "Justice League (2001) seasons 3, 4"
    body = next(b for b in sonarr.posted if b["tvdbId"] == 76320)
    assert body["addOptions"]["monitor"] == "none"
    assert body["addOptions"]["searchForMissingEpisodes"] is False
    assert body["rootFolderPath"] == "/tv" and body["qualityProfileId"] == 9
    (put,) = sonarr.put
    assert put["monitored"] is True
    assert {s["seasonNumber"]: s["monitored"] for s in put["seasons"]} == {
        1: False, 2: False, 3: True, 4: True,
    }  # fmt: skip
    assert sonarr.commands == [
        {"name": "SeasonSearch", "seriesId": put["id"], "seasonNumber": n} for n in (3, 4)
    ]
    assert ("GET", "/api/v3/series/lookup", {"term": "X-Men"}) not in sonarr.calls


def test_a_series_already_there_gets_only_the_missing_seasons(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    there = dict(JL, id=7, monitored=True,
                 seasons=[{"seasonNumber": n, "monitored": n == 3} for n in (1, 2, 3, 4)])  # fmt: skip
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS, existing=[there])
    _part(library, make_catalog, sonarr, dry_run=False)
    assert not [b for b in sonarr.posted if b.get("tvdbId") == 76320]
    assert [s["seasonNumber"] for s in sonarr.put[0]["seasons"] if s["monitored"]] == [3, 4]
    assert sonarr.commands == [{"name": "SeasonSearch", "seriesId": 7, "seasonNumber": 4}]

    done = dict(there, seasons=[{"seasonNumber": n, "monitored": n >= 3} for n in (1, 2, 3, 4)])
    again = FakeArr("series", lookups=SONARR_LOOKUPS, existing=[done])
    out = _part(library, make_catalog, again, dry_run=False)
    assert "x-men" in out["shows"]["present"]
    assert again.put == [] and again.commands == []


def test_seasons_on_disk_under_the_series_count_as_files(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    library.execute("INSERT INTO shows (id, title) VALUES ('justice-league', 'Justice League')")
    library.execute(
        "INSERT INTO episodes (show_id, season, episode, file_path)"
        " VALUES ('justice-league', 4, 1, '/sources/tv/Justice League/S04E01.mkv')"
    )
    found, with_files, _ = wanted(library, load_catalog(make_catalog(overrides=JLU)))
    assert "x-men" not in [w.id for w in found]
    assert with_files == 3


def test_a_dry_run_asks_for_no_seasons(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    sonarr = FakeArr("series", lookups={**SONARR_LOOKUPS, "tvdb:76320": [JL]})
    out = _part(library, make_catalog, sonarr, dry_run=True)
    assert "x-men" in [a["id"] for a in out["shows"]["added"]]
    assert sonarr.posted == [] and sonarr.put == [] and sonarr.commands == []


def test_a_tv_movie_made_of_episodes_is_never_asked_of_radarr(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """overrides.yaml `episodes_of`: it comes down with its series and `ingest assemble`
    joins it, so it is neither wanted nor counted until then."""
    overrides = (
        "shows:\n  - { show: halloweentown, year: 1998,"
        " episodes_of: { show: the-simpsons, episodes: [S10E04] } }\n"
    )
    found, with_files, _ = wanted(library, load_catalog(make_catalog(overrides=overrides)))
    assert "halloweentown" not in [w.id for w in found]
    assert with_files == 2  # the-simpsons and dexters-laboratory, as before


def test_a_tv_movie_whose_series_nobody_carries_is_asked_for_by_season(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """`episodes_of` with a `tvdb_id` (Heidi (1993) is a two-part Disney Channel miniseries
    on TheTVDB): the series' seasons holding those episodes are asked of Sonarr, like
    `part_of`, until any of them is on disk."""
    overrides = (
        "shows:\n  - { show: halloweentown, year: 1998, episodes_of:"
        " { show: justice-league, tvdb_id: 76320, episodes: [S03E01, S04E02] } }\n"
    )
    catalog = load_catalog(make_catalog(overrides=overrides))
    found, _, _ = wanted(library, catalog)
    w = next(w for w in found if w.id == "halloweentown")
    assert (w.kind, w.part_of) == ("show", (76320, (3, 4)))  # Sonarr's, not Radarr's
    sonarr = FakeArr("series", lookups={**SONARR_LOOKUPS, "tvdb:76320": [JL]})
    radarr = FakeArr("movie", lookups=RADARR_LOOKUPS)
    out = asdict(acquire(library, catalog, sonarr=sonarr, radarr=radarr, dry_run=False))
    assert "halloweentown" in [a["id"] for a in out["shows"]["added"]]
    assert not [b for b in radarr.posted if b.get("title") == "Halloweentown"]

    library.execute("INSERT INTO shows (id, title) VALUES ('justice-league', 'Justice League')")
    library.execute(
        "INSERT INTO episodes (show_id, season, episode, file_path)"
        " VALUES ('justice-league', 3, 1, '/media/sources/tv/Justice League/S03E01.mkv')"
    )
    found, _, _ = wanted(library, catalog)
    assert "halloweentown" not in [w.id for w in found]


# --- seasons that can never air (Nov 9 2026) --------------------------------------------------


def aired(series_id: int, *seasons: tuple[int, str]) -> list[dict[str, Any]]:
    """Two episodes per season, the first on the given date."""
    return [{"seriesId": series_id, "seasonNumber": n, "episodeNumber": e, "airDate": d}
            for n, d in seasons for e in (1, 2)]  # fmt: skip


def live(title: str, ident: int, tvdb: int, year: int, seasons: list[int]) -> dict[str, Any]:
    return series(title, year, tvdb, seasons={n: True for n in seasons}) | {
        "id": ident, "path": f"/tv/{title} ({year})", "monitored": True,
        "monitorNewItems": "all",
    }  # fmt: skip


SIMPSONS = live("The Simpsons", 1, 71663, 1989, [1, 22, 23])
SIMPSONS_EPS = aired(1, (1, "1989-12-17"), (22, "2010-09-26"), (23, "2011-09-25"))


def _trim(
    library: sqlite3.Connection, make_catalog: MakeCatalog, sonarr: FakeArr, **kw: Any
) -> dict[str, Any]:
    catalog = load_catalog(make_catalog(**kw.pop("files", {})))
    dry_run = kw.pop("dry_run", False)
    out: dict[str, Any] = asdict(
        acquire(library, catalog, sonarr=sonarr, radarr=None, dry_run=dry_run, **kw)
    )
    return out


def test_seasons_first_aired_after_2010_are_unmonitored(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """Simulated years end in 2010, so a season that began later never airs (unless the show
    airs on moved dates: next test). It is unmonitored, Sonarr adds no new seasons, and its
    unfinished downloads are cancelled; a season that began by 2010 stays. A cancelled
    download that has downloaded anything stays in Deluge (private trackers count removing
    it as a hit-and-run), relabelled for the reaper."""
    queue = [
        # A queued pack of season 23 only, nothing downloaded yet: cancelled and removed.
        {"id": 50, "seriesId": 1, "downloadId": "a", "seasonNumber": 23, "status": "queued",
         "trackedDownloadState": "downloading", "size": 100, "sizeleft": 100},
        {"id": 51, "seriesId": 1, "downloadId": "a", "seasonNumber": 23, "status": "queued",
         "trackedDownloadState": "downloading", "size": 100, "sizeleft": 100},
        # Season 23 only, partly downloaded: cancelled, kept in Deluge.
        {"id": 55, "seriesId": 1, "downloadId": "d", "seasonNumber": 23, "status": "downloading",
         "trackedDownloadState": "downloading", "size": 100, "sizeleft": 40},
        # Season 23 only, progress unknown: cancelled, kept in Deluge.
        {"id": 56, "seriesId": 1, "downloadId": "e", "seasonNumber": 23, "status": "queued",
         "trackedDownloadState": "downloading"},
        # Finished, or also holding season 22: left alone.
        {"id": 52, "seriesId": 1, "downloadId": "b", "seasonNumber": 23, "status": "completed",
         "trackedDownloadState": "importPending"},
        {"id": 53, "seriesId": 1, "downloadId": "c", "seasonNumber": 22, "status": "queued",
         "trackedDownloadState": "downloading"},
        {"id": 54, "seriesId": 1, "downloadId": "c", "seasonNumber": 23, "status": "queued",
         "trackedDownloadState": "downloading"},
    ]  # fmt: skip
    sonarr = FakeArr("series", existing=[SIMPSONS], episodes={1: SIMPSONS_EPS}, queue=queue,
                     lookups=SONARR_LOOKUPS)  # fmt: skip
    out = _trim(library, make_catalog, sonarr)
    assert out["shows"]["trimmed"] == [
        {"id": "the-simpsons", "title": "The Simpsons", "seasons": [23], "cancelled": 3}
    ]
    (put,) = [p for p in sonarr.put if p.get("id") == 1]
    assert {x["seasonNumber"]: x["monitored"] for x in put["seasons"]} == {
        1: True, 22: True, 23: False,
    }  # fmt: skip
    assert put["monitorNewItems"] == "none"
    keep = {"removeFromClient": "false", "blocklist": "false", "skipRedownload": "true",
            "changeCategory": "true"}  # fmt: skip
    assert sonarr.deleted == [
        ("/api/v3/queue/50", {"removeFromClient": "true", "blocklist": "false"}),
        ("/api/v3/queue/55", keep),
        ("/api/v3/queue/56", keep),
    ]
    # Run again: nothing left to trim.
    done = live("The Simpsons", 1, 71663, 1989, [1, 22]) | {"seasons": put["seasons"]}
    again = FakeArr("series", existing=[done], episodes={1: SIMPSONS_EPS}, lookups=SONARR_LOOKUPS)
    assert _trim(library, make_catalog, again)["shows"]["trimmed"] == []
    assert again.put == []


def test_shows_on_moved_dates_keep_every_season(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """A pretend premiere (synthetic.yaml, or the mini's /admin: `shifted`) or a US debut
    moves the dates, so a later season may air after all."""
    falls = live("Gravity Falls", 2, 259972, 2012, [1, 2])  # synthetic.yaml premiere
    simpsons = SIMPSONS
    sonarr = FakeArr("series", existing=[falls, simpsons], lookups=SONARR_LOOKUPS,
                     episodes={1: SIMPSONS_EPS, 2: aired(2, (1, "2012-06-15"), (2, "2014-08-01"))})  # fmt: skip
    mini = [{"id": "the-simpsons", "title": "The Simpsons", "kind": "show",
             "channels": [{"id": "ktvu"}], "episodes": 3, "shifted": True}]  # fmt: skip
    out = _trim(library, make_catalog, sonarr, extra=mini)
    assert out["shows"]["trimmed"] == [] and sonarr.put == [] and sonarr.deleted == []


def test_seasons_another_show_airs_as_are_kept(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """overrides.yaml part_of (and episodes_of) seasons belong to a show of their own, which
    may have a pretend premiere: never trimmed."""
    overrides = (
        "shows:\n  - { show: x-men, year: 2011, part_of:"
        " { show: the-simpsons, tvdb_id: 71663, seasons: [23] } }\n"
    )
    sonarr = FakeArr("series", existing=[SIMPSONS], episodes={1: SIMPSONS_EPS},
                     lookups=SONARR_LOOKUPS)  # fmt: skip
    out = _trim(library, make_catalog, sonarr, files={"overrides": overrides})
    assert out["shows"]["trimmed"] == []


def test_series_no_channel_carries_are_left_alone(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    other = live("Sesame Street", 3, 79591, 1969, [41, 42])
    sonarr = FakeArr("series", existing=[other], lookups=SONARR_LOOKUPS,
                     episodes={3: aired(3, (41, "2010-09-27"), (42, "2011-09-26"))})  # fmt: skip
    assert _trim(library, make_catalog, sonarr)["shows"]["trimmed"] == []
    assert not any(path == "/api/v3/episode" for path in sonarr.gets)


def test_a_dry_run_trims_nothing(library: sqlite3.Connection, make_catalog: MakeCatalog) -> None:
    sonarr = FakeArr("series", existing=[SIMPSONS], episodes={1: SIMPSONS_EPS},
                     lookups=SONARR_LOOKUPS)  # fmt: skip
    out = _trim(library, make_catalog, sonarr, dry_run=True)
    assert out["shows"]["trimmed"] == [{"id": "the-simpsons", "title": "The Simpsons",
                                        "seasons": [23]}]  # fmt: skip
    assert sonarr.put == [] and sonarr.deleted == []


def test_trims_nothing_on_an_instance_with_other_root_folders(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    sonarr = FakeArr("series", roots=["/data/tv"], existing=[SIMPSONS],
                     episodes={1: SIMPSONS_EPS})  # fmt: skip
    out = _trim(library, make_catalog, sonarr)
    assert out["shows"]["error"] and out["shows"]["trimmed"] == []
    assert sonarr.put == [] and sonarr.deleted == []


def test_a_remake_with_the_same_title_is_told_apart_by_year(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """DuckTales (1987) and DuckTales (2017) share a title: a series matches the carried
    show with its first-aired year (within a year), and none when no year fits."""
    reboot = live("The Simpsons", 5, 999, 2021, [1, 2])
    eps = {5: aired(5, (1, "2021-05-01"), (2, "2022-05-01"))}
    mini = [{"id": "the-simpsons-2021", "title": "The Simpsons (2021)", "kind": "show",
             "year": 2021, "channels": [{"id": "custom-x"}], "shifted": True}]  # fmt: skip
    years = "shows:\n  - { show: the-simpsons, year: 1989 }\n"
    sonarr = FakeArr("series", existing=[reboot], episodes=eps, lookups=SONARR_LOOKUPS)
    out = _trim(library, make_catalog, sonarr, extra=mini, files={"overrides": years})
    assert out["shows"]["trimmed"] == [], "the 2021 show is shifted"
    alone = FakeArr("series", existing=[reboot], episodes=eps, lookups=SONARR_LOOKUPS)
    out = _trim(library, make_catalog, alone, files={"overrides": years})
    assert out["shows"]["trimmed"] == [], "only the 1989 show is carried: not this series"
    assert not any(path == "/api/v3/episode" for path in alone.gets)


# --- searching missing titles a batch at a time, in rotation (Dec 10 2026) ---------------


def ep(ident: int, series_id: int, season: int) -> dict[str, Any]:
    return {"id": ident, "seriesId": series_id, "seasonNumber": season, "episodeNumber": ident,
            "monitored": True, "hasFile": False}  # fmt: skip


def wanted_movie(ident: int, title: str, **kw: Any) -> dict[str, Any]:
    return {"id": ident, "title": title, "year": 1999, "tmdbId": 9000 + ident,
            "monitored": True, "hasFile": False, "isAvailable": True} | kw  # fmt: skip


def backlog() -> FakeArr:
    """sonarr-livetv with five missing seasons: NOVA 1-2 (series 1), Looney Tunes 1 (2),
    Garfield and Friends 1-2 (3)."""
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS, existing=[
        {"id": 1, "title": "NOVA", "tvdbId": 1}, {"id": 2, "title": "Looney Tunes", "tvdbId": 2},
        {"id": 3, "title": "Garfield and Friends", "tvdbId": 3}])  # fmt: skip
    sonarr.missing = [ep(10, 1, 1), ep(11, 1, 1), ep(12, 1, 2), ep(20, 2, 1), ep(30, 3, 1),
                      ep(31, 3, 2)]  # fmt: skip
    return sonarr


def seasons_searched(sonarr: FakeArr) -> list[tuple[int, int]]:
    return [(c["seriesId"], c["seasonNumber"]) for c in sonarr.commands
            if c["name"] == "SeasonSearch"]  # fmt: skip


def _search(
    db: sqlite3.Connection, catalog: Any, now: Any, sonarr: FakeArr | None = None,
    radarr: FakeArr | None = None, **kw: Any,
) -> dict[str, Any]:  # fmt: skip
    kw.setdefault("dry_run", False)
    out: dict[str, Any] = asdict(acquire(db, catalog, sonarr=sonarr, radarr=radarr, now=now, **kw))
    return out


def test_missing_seasons_are_searched_a_few_at_a_time(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """Dec 10 2026: one MissingEpisodeSearch a day sent ~800 queries to every indexer, and
    "IPTorrents (Live TV)" stopped at its 200 a day after the same first 10-30 shows every day
    (Looney Tunes and NOVA alone took ~140). About 70 of 105 shows never reached it. Now each
    pass searches only a few seasons (`seasons`), so a pass fits the budget, and the next pass
    takes the next ones: every season gets its turn."""
    from datetime import UTC, datetime, timedelta

    catalog = load_catalog(make_catalog())
    first = datetime(2026, 12, 10, 16, 0, tzinfo=UTC)
    sonarr = backlog()
    out = _search(library, catalog, first, sonarr, seasons=2)
    assert seasons_searched(sonarr) == [(1, 1), (1, 2)]
    assert "MissingEpisodeSearch" not in [c["name"] for c in sonarr.commands]
    assert out["shows"]["searched_missing"] is True
    assert out["shows"]["searched"] == ["NOVA S1", "NOVA S2"]

    sonarr = backlog()
    _search(library, catalog, first + timedelta(hours=6), sonarr, seasons=2)
    assert seasons_searched(sonarr) == [(2, 1), (3, 1)], "the next ones, never the same"
    sonarr = backlog()
    _search(library, catalog, first + timedelta(hours=12), sonarr, seasons=2)
    assert seasons_searched(sonarr) == [(3, 2), (1, 1)], "then round again from the oldest"


def test_a_season_that_found_nothing_goes_to_the_back(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """A season whose search grabbed nothing waits behind every season not yet searched and
    every one whose last search grabbed something, so the budget isn't spent on the same
    seasons each day. One that grabbed something but is still missing episodes comes next."""
    from datetime import UTC, datetime, timedelta

    catalog = load_catalog(make_catalog())
    first = datetime(2026, 12, 10, 16, 0, tzinfo=UTC)
    _search(library, catalog, first, backlog(), seasons=3)  # NOVA S1, S2, Looney Tunes S1
    sonarr = backlog()
    sonarr.grabbed = [{"date": "2026-12-10T17:00:00Z", "seriesId": 1, "episodeId": 12,
                       "episode": {"seasonNumber": 2}}]  # fmt: skip
    out = _search(library, catalog, first + timedelta(hours=6), sonarr, seasons=4)
    assert seasons_searched(sonarr) == [(3, 1), (3, 2), (1, 2), (1, 1)]
    assert out["shows"]["searched"] == ["Garfield and Friends S1", "Garfield and Friends S2",
                                        "NOVA S2", "NOVA S1 (1 empty)"]  # fmt: skip


def test_a_restart_soon_after_a_pass_searches_nothing(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """A rig restart runs a pass at once (Dec 6: the startup search spent the whole day's
    IPTorrents budget in 12 minutes). Batches are at least five hours apart."""
    from datetime import UTC, datetime, timedelta

    catalog = load_catalog(make_catalog())
    first = datetime(2026, 12, 10, 16, 0, tzinfo=UTC)
    _search(library, catalog, first, backlog(), seasons=2)
    sonarr = backlog()
    out = _search(library, catalog, first + timedelta(hours=4, minutes=59), sonarr, seasons=2)
    assert seasons_searched(sonarr) == [] and out["shows"]["searched_missing"] is False
    sonarr = backlog()
    _search(library, catalog, first + timedelta(hours=5), sonarr, seasons=2)
    assert seasons_searched(sonarr) == [(2, 1), (3, 1)]


def test_seasons_being_downloaded_and_dry_runs_are_not_searched(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    from datetime import UTC, datetime

    catalog = load_catalog(make_catalog())
    now = datetime(2026, 12, 10, 16, 0, tzinfo=UTC)
    sonarr = backlog()
    _search(library, catalog, now, sonarr, seasons=2, dry_run=True)
    assert sonarr.commands == [], "a dry run searches nothing"
    sonarr = backlog()
    sonarr.queue = [{"id": 5, "seriesId": 1, "episodeId": e, "downloadId": "D", "status":
                     "downloading", "episode": {"seasonNumber": 1}} for e in (10, 11)]  # fmt: skip
    _search(library, catalog, now, sonarr, seasons=2)
    assert seasons_searched(sonarr) == [(1, 2), (2, 1)], "NOVA S1 is all in the queue"


def test_missing_movies_rotate_the_same_way(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """Radarr's MissingMoviesSearch searched all 38 missing movies every day (~76 of the 200
    IPTorrents queries) and found none. Movies take turns like seasons do (`movies` a pass),
    in one MoviesSearch. Movies with a file, unmonitored or not yet out aren't searched."""
    from datetime import UTC, datetime, timedelta

    catalog = load_catalog(make_catalog())
    first = datetime(2026, 12, 10, 16, 0, tzinfo=UTC)

    def radarr() -> FakeArr:
        arr = FakeArr("movie", lookups=RADARR_LOOKUPS)
        arr.existing = [wanted_movie(1, "Bejewelled"), wanted_movie(2, "Far From Home"),
                        wanted_movie(3, "Back Home"), wanted_movie(4, "Had", hasFile=True),
                        wanted_movie(5, "Off", monitored=False),
                        wanted_movie(6, "Soon", isAvailable=False)]  # fmt: skip
        return arr

    arr = radarr()
    out = _search(library, catalog, first, radarr=arr, movies=2)
    assert arr.commands == [{"name": "MoviesSearch", "movieIds": [1, 2]}]
    assert out["movies"]["searched"] == ["Bejewelled", "Far From Home"]
    arr = radarr()
    arr.grabbed = [{"date": "2026-12-10T18:00:00Z", "movieId": 2}]
    _search(library, catalog, first + timedelta(hours=6), radarr=arr, movies=2)
    assert arr.commands == [{"name": "MoviesSearch", "movieIds": [3, 2]}]


def test_no_search_while_every_indexer_is_down(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """Radarr backs off from failing indexers; a search then finds nothing (Nov 9: "0 active
    indexers"). It is skipped, not recorded, so the next pass tries again."""
    from datetime import UTC, datetime

    catalog = load_catalog(make_catalog())
    radarr = FakeArr("movie", lookups=RADARR_LOOKUPS)
    radarr.existing = [wanted_movie(1, "Bejewelled")]
    radarr.health = [{"type": "error", "source": "IndexerStatusCheck",
                      "message": "All indexers are unavailable due to failures"}]  # fmt: skip
    now = datetime(2026, 11, 9, 6, 0, tzinfo=UTC)
    out = _search(library, catalog, now, radarr=radarr)
    assert out["movies"]["searched_missing"] is False and radarr.commands == []
    radarr.health = [{"message": "Indexers unavailable due to failures: Bitmagnet, IPT"}]
    out = _search(library, catalog, now, radarr=radarr)
    assert out["movies"]["searched_missing"] is False, "every search indexer is named"
    radarr.health = [{"message": "Indexers unavailable due to failures: IPT"}]
    out = _search(library, catalog, now, radarr=radarr)
    assert out["movies"]["searched_missing"] is True, "Bitmagnet still searches"


def test_no_episode_search_while_every_search_indexer_is_down(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """Sonarr's words for it (Nov 10): "All search-capable indexers are temporarily
    unavailable due to recent indexer errors". Skipped and not recorded."""
    from datetime import UTC, datetime

    catalog = load_catalog(make_catalog())
    sonarr = backlog()
    sonarr.health = [{"message": "All search-capable indexers are temporarily unavailable"
                                 " due to recent indexer errors"}]  # fmt: skip
    now = datetime(2026, 11, 11, 2, 0, tzinfo=UTC)
    out = _search(library, catalog, now, sonarr)
    assert out["shows"]["searched_missing"] is False and seasons_searched(sonarr) == []
    sonarr.health = []
    out = _search(library, catalog, now, sonarr)
    assert out["shows"]["searched_missing"] is True


# --- not searching while the seedbox is full (Nov 12 2026) --------------------------------


def test_with_search_off_titles_are_added_but_nothing_is_searched(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """Nov 12: the seedbox sat at its quota with its private-tracker downloads held, and
    the daily search still grabbed three movies there. With search off (RC_ACQUIRE_SEARCH=off)
    titles are still added, but nothing is searched: not on add and not the daily search,
    which isn't recorded, so it runs on the first pass after search is back on."""
    from datetime import UTC, datetime

    catalog = load_catalog(make_catalog())
    now = datetime(2026, 11, 12, 22, 0, tzinfo=UTC)
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS)
    radarr = FakeArr("movie", lookups=RADARR_LOOKUPS)
    out = asdict(acquire(library, catalog, sonarr=sonarr, radarr=radarr, dry_run=False,
                         now=now, search=False))  # fmt: skip
    assert out["searching"] is False
    assert [a["id"] for a in out["movies"]["added"]] == ["halloweentown"]
    assert radarr.posted[0]["addOptions"]["searchForMovie"] is False
    assert all(b["addOptions"]["searchForMissingEpisodes"] is False for b in sonarr.posted)
    assert sonarr.commands == [] and radarr.commands == []
    assert out["shows"]["searched_missing"] is False and out["movies"]["searched_missing"] is False

    radarr = FakeArr("movie", lookups=RADARR_LOOKUPS)
    radarr.existing = [wanted_movie(1, "Bejewelled")]
    out = asdict(acquire(library, catalog, sonarr=None, radarr=radarr, dry_run=False, now=now))
    assert out["searching"] is True
    assert [c["name"] for c in radarr.commands] == ["MoviesSearch"]


def test_with_search_off_seasons_are_monitored_but_not_searched(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    sonarr = FakeArr("series", lookups={**SONARR_LOOKUPS, "tvdb:76320": [JL]})
    _part(library, make_catalog, sonarr, dry_run=False, search=False)
    assert [s["seasonNumber"] for s in sonarr.put[0]["seasons"] if s["monitored"]] == [3, 4]
    assert sonarr.commands == []


@pytest.mark.parametrize(("value", "searching"), [("off", False), ("OFF", False), ("on", True),
                                                  ("", True)])  # fmt: skip
def test_acquire_cli_reads_rc_acquire_search(
    tmp_path: Path,
    make_catalog: MakeCatalog,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str,
    searching: bool,
) -> None:
    for name in ("SONARR", "RADARR"):
        monkeypatch.delenv(f"RC_{name}_LIVETV_URL", raising=False)
    monkeypatch.delenv("RC_PRIORITY_URL", raising=False)
    monkeypatch.setenv("RC_ACQUIRE_SEARCH", value)
    cli.main(["acquire", "--db", str(tmp_path / "rig.db"), "--catalog", str(make_catalog())])
    assert json.loads(capsys.readouterr().out)["searching"] is searching


@pytest.mark.parametrize(("seasons", "movies", "want"),
                         [("7", "0", (7, 0)), ("", "", (10, 3)), ("x", "-1", (10, 3))])  # fmt: skip
def test_acquire_cli_reads_how_many_a_pass_searches(
    tmp_path: Path,
    make_catalog: MakeCatalog,
    monkeypatch: pytest.MonkeyPatch,
    seasons: str,
    movies: str,
    want: tuple[int, int],
) -> None:
    seen: dict[str, Any] = {}
    real = acquire

    def spy(*args: Any, **kw: Any) -> Any:
        seen.update(kw)
        return real(*args, **kw)

    monkeypatch.setattr(cli, "acquire", spy)
    for name in ("SONARR", "RADARR"):
        monkeypatch.delenv(f"RC_{name}_LIVETV_URL", raising=False)
    monkeypatch.delenv("RC_PRIORITY_URL", raising=False)
    monkeypatch.setenv("RC_SEARCH_SEASONS", seasons)
    monkeypatch.setenv("RC_SEARCH_MOVIES", movies)
    cli.main(["acquire", "--db", str(tmp_path / "rig.db"), "--catalog", str(make_catalog())])
    assert (seen["seasons"], seen["movies"]) == want


# --- releasing finished downloads whose imports are encoded (Nov 11 2026) -----------------


def _pack(ident: int, download: str, state: str = "importPending") -> list[dict[str, Any]]:
    """A completed season pack in Sonarr's queue: one record per episode it was grabbed for."""
    status = "completed" if state.startswith("import") else "queued"
    return [{"id": ident + n, "seriesId": 1, "downloadId": download, "seasonNumber": 1,
             "status": status, "trackedDownloadState": state, "title": f"Pack {download}"}
            for n in range(3)]  # fmt: skip


def test_finished_downloads_whose_imports_are_encoded_leave_sonarrs_queue(
    library: sqlite3.Connection, make_catalog: MakeCatalog, tmp_path: Path
) -> None:
    """A pack with fewer files than the episodes Sonarr grabbed it for stays in its queue
    (importPending) after the import. When normalize deletes an imported file, Sonarr sees
    the episode without a file and imports it again from the seeding torrent: on Nov 11, 300
    episodes had come back that way. So once nothing Sonarr imported from a finished download
    is left on disk (normalize encoded and deleted all of it), acquire removes the download
    from the queue: kept in Deluge, relabelled sonarr-livetv-imported (the reaper's hold),
    and not searched for again."""
    tv = tmp_path / "livetv-tv"
    (tv / "Show (1999)" / "Season 01").mkdir(parents=True)
    (tv / "Show (1999)" / "Season 01" / "S01E04.mkv").write_bytes(b"x")
    queue = [
        *_pack(10, "done"),  # both imports encoded and deleted: released
        *_pack(20, "waiting"),  # one import still waits for normalize: kept
        *_pack(30, "importing", "importing"),  # Sonarr is importing right now: kept
        *_pack(40, "nothing"),  # nothing imported yet: kept
        *_pack(50, "downloading", "downloading"),  # unfinished: kept
    ]
    history = {
        "done": ["/tv/Show (1999)/Season 01/S01E01.mkv", "/tv/Show (1999)/Season 01/S01E02.mkv"],
        "waiting": ["/tv/Show (1999)/Season 01/S01E03.mkv",
                    "/tv/Show (1999)/Season 01/S01E04.mkv"],
        "importing": ["/tv/Show (1999)/Season 01/S01E05.mkv"],
    }  # fmt: skip
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS, queue=queue, history=history)
    out = _trim(library, make_catalog, sonarr, livetv_tv=tv)
    assert out["shows"]["released"] == [{"title": "Pack done", "imported": 2}]
    assert sonarr.deleted == [("/api/v3/queue/10", {
        "removeFromClient": "false", "blocklist": "false", "skipRedownload": "true",
        "changeCategory": "true"})]  # fmt: skip

    dry = FakeArr("series", lookups=SONARR_LOOKUPS, queue=queue, history=history)
    out = _trim(library, make_catalog, dry, livetv_tv=tv, dry_run=True)
    assert out["shows"]["released"] == [{"title": "Pack done", "imported": 2}]
    assert dry.deleted == [], "a dry run removes nothing"


def test_nothing_is_released_without_the_download_folder(
    library: sqlite3.Connection, make_catalog: MakeCatalog, tmp_path: Path
) -> None:
    """An unmounted or empty LiveTV share looks like every import was deleted: never act on
    that. Without --livetv-tv the queue isn't read at all."""
    history = {"done": ["/tv/Show (1999)/Season 01/S01E01.mkv"]}
    (tmp_path / "empty").mkdir()
    for tv in (tmp_path / "missing", tmp_path / "empty"):
        sonarr = FakeArr("series", lookups=SONARR_LOOKUPS, queue=_pack(10, "done"),
                         history=history)  # fmt: skip
        out = _trim(library, make_catalog, sonarr, livetv_tv=tv)
        assert out["shows"]["released"] == [] and sonarr.deleted == []
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS, queue=_pack(10, "done"), history=history)
    _trim(library, make_catalog, sonarr)
    assert "/api/v3/history" not in sonarr.gets and sonarr.deleted == []


def test_downloads_are_released_after_normalize_deletes_their_imports(tmp_path: Path) -> None:
    """Acquire runs before normalize, so it finds the files Sonarr imported again since the
    last cycle and releases nothing; normalize then deletes them, and Sonarr imports them
    again before the next cycle (120 episodes of 8 packs, every cycle, Nov 18). The rig
    releases once more right after normalize, while they are gone."""
    tv = tmp_path / "livetv-tv"
    (tv / "Other (2001)").mkdir(parents=True)
    history = {"done": ["/tv/Show (1999)/Season 01/S01E01.mkv"]}
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS, queue=_pack(10, "done"), history=history)
    out = asdict(release(sonarr, tv, dry_run=False))
    assert out["released"] == [{"title": "Pack done", "imported": 1}] and out["error"] is None
    assert [path for path, _ in sonarr.deleted] == ["/api/v3/queue/10"]

    dry = FakeArr("series", lookups=SONARR_LOOKUPS, queue=_pack(10, "done"), history=history)
    assert asdict(release(dry, tv, dry_run=True))["released"] and dry.deleted == []


def test_release_refuses_an_instance_that_is_unset_or_not_the_live_tv_one(tmp_path: Path) -> None:
    tv = tmp_path / "livetv-tv"
    (tv / "Other (2001)").mkdir(parents=True)
    assert release(None, tv, dry_run=False).error == (
        "set RC_SONARR_LIVETV_URL and RC_SONARR_LIVETV_KEY"
    )
    plex = FakeArr("series", lookups=SONARR_LOOKUPS, queue=_pack(10, "done"),
                   history={"done": ["/tv/Show (1999)/Season 01/S01E01.mkv"]},
                   roots=["/data/tv"])  # fmt: skip
    out = release(plex, tv, dry_run=False)
    assert out.error and "not releasing" in out.error
    assert out.released == [] and plex.deleted == [] and "/api/v3/queue" not in plex.gets


def test_release_cli_prints_what_it_released_and_never_the_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS, queue=_pack(10, "done"),
                     history={"done": ["/tv/Show (1999)/Season 01/S01E01.mkv"]})  # fmt: skip
    monkeypatch.setattr(cli, "json_request", lambda url, headers, timeout=30: sonarr)
    monkeypatch.setenv("RC_SONARR_LIVETV_URL", "http://sonarr:8990")
    monkeypatch.setenv("RC_SONARR_LIVETV_KEY", "sonarr-secret-key")
    tv = tmp_path / "livetv-tv"
    (tv / "Other (2001)").mkdir(parents=True)
    args = ["release", "--db", str(tmp_path / "rig.db"), "--livetv-tv", str(tv)]
    assert cli.main(args) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["released"] == [{"title": "Pack done", "imported": 1}]
    assert "secret" not in captured.out + captured.err

    assert cli.main(["release", "--db", str(tmp_path / "rig.db")]) == 2, "needs --livetv-tv"
    monkeypatch.delenv("RC_SONARR_LIVETV_URL")
    assert cli.main(args) == 1


def test_a_present_series_with_no_episodes_is_refreshed(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """17 series added on Nov 8 2026 still had no episodes three weeks later: their first
    refresh never happened, so Sonarr had nothing to search for, and acquire called them
    present. It still does, but asks for the refresh."""
    xmen = {"id": 4, "title": "X-Men", "tvdbId": 76115, "tmdbId": 0, "monitored": True}
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS, existing=[xmen])
    out = _run(library, make_catalog, sonarr, None)
    assert "x-men" in out["shows"]["present"]
    assert out["shows"]["refreshed"] == [{"id": "x-men", "title": "X-Men"}]
    assert {"name": "RefreshSeries", "seriesId": 4} in sonarr.commands

    dry = FakeArr("series", lookups=SONARR_LOOKUPS, existing=[xmen])
    assert _run(library, make_catalog, dry, None, dry_run=True)["shows"]["refreshed"]
    assert dry.commands == []


def test_a_present_series_with_nothing_monitored_and_no_files_is_monitored_again(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """After that late refresh, none of the 17 had a monitored episode: the add's "monitor
    all" had come and gone. Acquire monitors them all again (trim_seasons then drops the
    seasons that can never air). A series with anything monitored or on disk, or that is
    unmonitored itself, was left that way on purpose."""
    xmen = {"id": 4, "title": "X-Men", "tvdbId": 76115, "tmdbId": 0, "monitored": True}
    eps = [{"id": 40, "seasonNumber": 1, "episodeNumber": 1, "monitored": False},
           {"id": 41, "seasonNumber": 1, "episodeNumber": 2, "monitored": False}]  # fmt: skip
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS, existing=[xmen], episodes={4: eps})
    out = _run(library, make_catalog, sonarr, None)
    assert out["shows"]["remonitored"] == [{"id": "x-men", "title": "X-Men"}]
    assert {"series": [{"id": 4, "monitored": True}],
            "monitoringOptions": {"monitor": "all"}} in sonarr.posted  # fmt: skip

    for series_, episodes in (
        (xmen, [eps[0] | {"monitored": True}, eps[1]]),
        (xmen, [eps[0] | {"hasFile": True}, eps[1]]),
        (xmen | {"monitored": False}, eps),
    ):
        left = FakeArr("series", lookups=SONARR_LOOKUPS, existing=[series_],
                       episodes={4: episodes})  # fmt: skip
        again = _run(library, make_catalog, left, None)
        assert again["shows"]["remonitored"] == [] and again["shows"]["refreshed"] == []
        assert not [p for p in left.posted if "monitoringOptions" in p]
        assert "RefreshSeries" not in [c["name"] for c in left.commands]


DEXTER = {"id": 3, "title": "Dexter's Laboratory", "year": 1996, "tvdbId": 77992, "tmdbId": 0,
          "path": "/tv/Dexter's Laboratory (1996)", "monitored": True, "seasons": []}  # fmt: skip


def test_episodes_the_rig_encoded_and_deleted_are_unmonitored(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """Sonarr's "unmonitor deleted episodes" left the 45 Gilligan's Island episodes normalize
    had deleted (Nov 29 2026) monitored and wanted, for the daily search to fetch again. The
    rig's database knows which ones it encoded and deleted the download of: Dexter's
    Laboratory S01E01 in the fixture. Only those are unmonitored."""
    eps = [{"id": 30, "seasonNumber": 1, "episodeNumber": 1, "monitored": True},
           {"id": 31, "seasonNumber": 1, "episodeNumber": 2, "monitored": True}]  # fmt: skip
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS, existing=[DEXTER], episodes={3: eps})
    out = _run(library, make_catalog, sonarr, None)
    assert out["shows"]["unmonitored"] == [
        {"id": "dexters-laboratory", "title": "Dexter's Laboratory", "episodes": 1}
    ]
    assert {"episodeIds": [30], "monitored": False} in sonarr.put

    dry = FakeArr("series", lookups=SONARR_LOOKUPS, existing=[DEXTER], episodes={3: eps})
    assert _run(library, make_catalog, dry, None, dry_run=True)["shows"]["unmonitored"]
    assert dry.put == []

    done = [eps[0] | {"monitored": False}, eps[1]]
    again = FakeArr("series", lookups=SONARR_LOOKUPS, existing=[DEXTER], episodes={3: done})
    assert _run(library, make_catalog, again, None)["shows"]["unmonitored"] == []
    assert again.put == []


def test_an_encode_whose_source_is_still_there_keeps_its_episode_monitored(
    library: sqlite3.Connection, make_catalog: MakeCatalog
) -> None:
    """Plex's copies are never deleted, and their numbering may not be TheTVDB's (Mission
    Hill): only an encode whose Live TV download was deleted counts."""
    library.execute("UPDATE episodes SET source_deleted_at = NULL")
    eps = [{"id": 30, "seasonNumber": 1, "episodeNumber": 1, "monitored": True}]
    sonarr = FakeArr("series", lookups=SONARR_LOOKUPS, existing=[DEXTER], episodes={3: eps})
    assert _run(library, make_catalog, sonarr, None)["shows"]["unmonitored"] == []
    assert sonarr.put == []
