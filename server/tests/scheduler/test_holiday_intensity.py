"""Holiday intensity and explicit windows (Brandon, Nov 28 2026: "turn on the Christmas holiday
for the scheduler and make it aggressive. I want wall to wall christmas movies and tv episodes
starting now").

An `aggressive` holiday, inside its window:
- movie channels run the holiday's marathon every day, not only on the holiday, from the
  holiday movies carried anywhere on the dial (their own first), when there are enough of them;
- series channels in `on` mode air their shows' holiday episodes nearly every pick, and an
  episode may come back once it hasn't aired for a few hours.
The debut rule, full runtimes and back-to-back slots all still hold.
"""

import itertools
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from retro_cable.catalog import Catalog
from retro_cable.catalog.holidays import (
    AGGRESSIVE_RERUN_HOURS,
    in_season,
    in_window,
    season,
    window,
)
from retro_cable.catalog.models import Holiday
from retro_cable.scheduler import Library, Program, Scheduler, Slot
from tests.conftest import MakeCatalog
from tests.scheduler.holiday_fixtures import CHANNELS, days, holiday_catalog, holiday_library

NY = ZoneInfo("America/New_York")

AGGRESSIVE = """
holidays:
  - id: halloween
    name: Halloween
    rule: { type: fixed, month: 10, day: 31 }
    window_days: 7
    strength: strong
    default_mode: "on"
  - id: christmas
    name: Christmas
    rule: { type: fixed, month: 12, day: 25 }
    window_days: 25
    window_start: "11-28"
    window_end: "12-26"
    strength: strong
    intensity: aggressive
    default_mode: "on"
    channels: { nick: "off" }
"""

NORMAL = AGGRESSIVE.replace("intensity: aggressive", "intensity: normal")

MORE_CHANNELS = (
    CHANNELS
    + """
  - id: movie-two
    name: Movie Two
    type: movie
    identity:
      - { from: 1990-01-01, number: 32, call_sign: MOV2 }
"""
)

CARRIAGE = """
carriage:
  - { show: the-simpsons, title: The Simpsons, channel: ktvu, from: 1990-01-01 }
  - { show: peanuts-holiday-specials, title: Peanuts holiday specials, channel: ktvu, from: 1990-01-01, weight: 0.5 }
  - { show: doug, title: Doug, channel: disney, from: 1990-01-01 }
  - { show: christmas-three, title: A Christmas Three, channel: disney, from: 1990-01-01, kind: movie }
  - { show: plain-movie, title: Plain Movie, channel: disney-movies, from: 1990-01-01, kind: movie }
  - { show: brink, title: Brink!, channel: disney-movies, from: 1990-01-01, kind: movie }
  - { show: christmas-one, title: Christmas One, channel: disney-movies, from: 1990-01-01, kind: movie }
  - { show: christmas-two, title: Christmas Two, channel: disney-movies, from: 1990-01-01, kind: movie }
  - { show: christmas-future, title: Christmas Future, channel: disney-movies, from: 1990-01-01, kind: movie }
  - { show: brink, title: Brink!, channel: movie-two, from: 1990-01-01, kind: movie }
  - { show: the-simpsons, title: The Simpsons, channel: nick, from: 1990-01-01 }
"""  # fmt: skip

XMAS_MOVIES = {"christmas-one", "christmas-two", "christmas-three", "christmas-future"}


def _movie(show: str, title: str, premiere: date, minutes: int) -> Program:
    return Program(
        show=show,
        kind="movie",
        title=title,
        season=None,
        episode=None,
        episode_title="",
        air_date=premiere,
        seconds=minutes * 60,
        path=f"movies/{show}.mp4",
    )


def library() -> Library:
    base = holiday_library()
    movies = {
        **base.movies,
        "plain-movie": _movie("plain-movie", "Plain Movie", date(1990, 6, 1), 92),
        "christmas-one": _movie("christmas-one", "Christmas One", date(1995, 12, 1), 90),
        "christmas-two": _movie("christmas-two", "Christmas Two", date(1996, 11, 1), 95),
        # Carried only by Disney Channel: movie channels borrow it while it's aggressive.
        "christmas-three": _movie("christmas-three", "A Christmas Three", date(1997, 12, 10), 88),
        # Never before its premiere, however aggressive.
        "christmas-future": _movie("christmas-future", "Christmas Future", date(1999, 12, 5), 91),
    }
    bumpers = {**base.bumpers, "movie-two": base.bumpers["disney-movies"]}
    return Library.build(dict(base.episodes), movies, bumpers)


def at(d: date, hh: int, mm: int = 0) -> datetime:
    return datetime.combine(d, time(hh, mm), NY)


def catalog(make_catalog: MakeCatalog, holidays: str = AGGRESSIVE) -> Catalog:
    return holiday_catalog(
        make_catalog, channels=MORE_CHANNELS, carriage=CARRIAGE, holidays=holidays
    )


@pytest.fixture
def hot(make_catalog: MakeCatalog) -> Scheduler:
    return Scheduler(catalog(make_catalog), library(), seed=5)


@pytest.fixture
def mild(make_catalog: MakeCatalog) -> Scheduler:
    return Scheduler(catalog(make_catalog, NORMAL), library(), seed=5)


NOV28 = date(1998, 11, 28)


def programs(slots: list[Slot] | tuple[Slot, ...]) -> list[Slot]:
    return [s for s in slots if s.kind in ("episode", "movie")]


# --- windows ------------------------------------------------------------------------------


def test_window_start_and_end_override_window_days(hot: Scheduler) -> None:
    christmas = hot.tagger.holidays["christmas"]
    assert window(christmas, 2026) == (date(2026, 11, 28), date(2026, 12, 26))
    # The season is the window when it starts before the holiday's month.
    assert season(christmas, 2026) == (date(2026, 11, 28), date(2026, 12, 26))
    assert not in_window(christmas, date(2026, 11, 27))
    assert in_window(christmas, date(2026, 11, 28)) and in_window(christmas, date(2026, 12, 26))
    assert not in_window(christmas, date(2026, 12, 27))


def test_window_start_on_feb_29_falls_back_to_feb_28() -> None:
    h = Holiday.model_validate(
        {
            "id": "leap",
            "name": "Leap",
            "rule": {"type": "fixed", "month": 3, "day": 10},
            "window_days": 1,
            "window_start": "02-29",
            "strength": "low",
            "default_mode": "on",
        }
    )
    assert window(h, 1999)[0] == date(1999, 2, 28)
    assert window(h, 2000)[0] == date(2000, 2, 29)


@pytest.mark.parametrize(
    "extra",
    [{"window_start": "12-26"}, {"window_end": "12-24"}, {"window_start": "13-01"}],
)
def test_a_window_must_contain_its_holiday(extra: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        Holiday.model_validate(
            {
                "id": "christmas",
                "name": "Christmas",
                "rule": {"type": "fixed", "month": 12, "day": 25},
                "window_days": 25,
                "strength": "strong",
                "default_mode": "on",
                **extra,
            }
        )


def test_nothing_is_christmas_the_day_before_the_window(hot: Scheduler) -> None:
    nov27 = date(1998, 11, 27)
    for channel in ("ktvu", "disney", "disney-movies", "movie-two"):
        # Until midnight: the broadcast day runs on into Nov 28, which is in the window.
        before = [s for s in hot.day(channel, nov27) if s.start < at(nov27 + timedelta(days=1), 0)]
        assert before and not any(s.holiday == "christmas" for s in before)


def test_the_window_runs_through_its_end(hot: Scheduler) -> None:
    dec26 = date(1998, 12, 26)
    assert all(s.holiday == "christmas" for s in programs(hot.day("disney-movies", dec26)))
    assert not any(s.holiday for s in hot.day("disney-movies", date(1998, 12, 27)))


# --- movie channels -----------------------------------------------------------------------


@pytest.mark.parametrize("channel", ["disney-movies", "movie-two"])
def test_movie_channels_run_christmas_movies_wall_to_wall(hot: Scheduler, channel: str) -> None:
    slots = hot.day(channel, NOV28)
    movies = programs(slots)
    assert movies
    assert all(s.holiday == "christmas" and s.show in XMAS_MOVIES for s in movies)
    # Movie Two carries no Christmas movie: it borrows the lineup's, Disney Channel's too.
    assert {s.show for s in movies} == {"christmas-one", "christmas-two", "christmas-three"}
    for a, b in itertools.pairwise(movies):
        assert a.show != b.show
    assert slots[0].start == at(NOV28, 5)
    assert slots[-1].end == at(NOV28 + timedelta(days=1), 5)


def test_no_christmas_movie_airs_before_its_premiere(hot: Scheduler) -> None:
    for d in days(date(1999, 11, 28), 8):  # Christmas Future premieres Dec 5 1999
        for s in hot.day("disney-movies", d):
            if s.show == "christmas-future":
                assert s.start.astimezone(NY).date() >= date(1999, 12, 5)
    assert any(s.show == "christmas-future" for s in hot.day("disney-movies", date(1999, 12, 6)))


def test_movie_channels_start_the_marathon_at_different_places(
    make_catalog: MakeCatalog,
) -> None:
    firsts = set()
    for seed in range(6):
        s = Scheduler(catalog(make_catalog), library(), seed=seed)
        a = programs(s.day("disney-movies", NOV28))[0].show
        b = programs(s.day("movie-two", NOV28))[0].show
        firsts.add(a == b)
    assert False in firsts  # not always the same movie at the same moment


def test_too_few_christmas_movies_is_no_marathon_before_the_day(hot: Scheduler) -> None:
    # Nov 28 1996: only Christmas One and Two have premiered (3 h 5 min, under the minimum),
    # so Disney Movies runs its usual rotation, Christmas movies included.
    movies = programs(hot.day("disney-movies", date(1996, 11, 28)))
    assert any(s.show == "plain-movie" for s in movies)
    # On the holiday itself the marathon runs whatever it has.
    dec25 = programs(hot.day("disney-movies", date(1996, 12, 25)))
    assert dec25 and all(s.holiday == "christmas" for s in dec25)


def test_normal_intensity_keeps_the_marathon_to_the_day(mild: Scheduler) -> None:
    movies = programs(mild.day("disney-movies", NOV28))
    assert any(s.holiday is None for s in movies)
    assert not any(s.show == "christmas-three" for s in movies)  # nothing borrowed
    dec25 = programs(mild.day("disney-movies", date(1998, 12, 25)))
    assert {s.show for s in dec25} == {"christmas-one", "christmas-two"}


# --- series channels ----------------------------------------------------------------------


def test_series_channels_air_christmas_episodes_all_day(hot: Scheduler) -> None:
    simpsons = [s for s in hot.day("ktvu", NOV28) if s.show == "the-simpsons"]
    assert simpsons
    christmas = [s for s in simpsons if s.holiday == "christmas"]
    assert len(christmas) / len(simpsons) >= 0.9
    # Evening too, where Brandon watches: not used up by the morning.
    evening = [s for s in simpsons if at(NOV28, 17) <= s.start < at(NOV28, 23)]
    assert evening and all(s.holiday == "christmas" for s in evening)


def test_a_christmas_episode_waits_hours_before_it_reruns(hot: Scheduler) -> None:
    gap = timedelta(hours=AGGRESSIVE_RERUN_HOURS)
    seen: dict[tuple[object, ...], datetime] = {}
    for s in hot.day("ktvu", NOV28):
        if s.holiday != "christmas" or s.kind != "episode":
            continue
        key = (s.show, s.season, s.episode)
        if key in seen:
            assert s.start - seen[key] >= gap, s.episode_title
        seen[key] = s.start


def test_normal_intensity_prefers_less(mild: Scheduler, hot: Scheduler) -> None:
    def share(sched: Scheduler) -> float:
        eps = [s for s in sched.day("ktvu", NOV28) if s.show == "the-simpsons"]
        return sum(1 for s in eps if s.holiday == "christmas") / len(eps)

    assert share(hot) > share(mild)


def test_mode_off_stays_off(hot: Scheduler) -> None:
    simpsons = [s for s in hot.day("nick", NOV28) if s.show == "the-simpsons"]
    assert simpsons
    assert sum(1 for s in simpsons if s.holiday == "christmas") <= len(simpsons) // 4


def test_series_channels_never_air_an_episode_before_its_debut(make_catalog: MakeCatalog) -> None:
    # A Simpsons library that starts in 1995: in 1994 nothing airs, however aggressive.
    base = library()
    late = {
        "the-simpsons": [
            replace(p, air_date=p.air_date + timedelta(days=5 * 365))
            for p in base.episodes["the-simpsons"]
            if p.air_date is not None
        ],
        "peanuts-holiday-specials": list(base.episodes["peanuts-holiday-specials"]),
        "doug": list(base.episodes["doug"]),
    }
    sched = Scheduler(
        catalog(make_catalog), Library.build(late, dict(base.movies), base.bumpers), seed=5
    )
    for s in sched.day("ktvu", date(1994, 12, 1)):
        if s.kind == "episode":
            assert s.air_date is not None and s.air_date <= s.start.astimezone(NY).date()


# --- invariants ---------------------------------------------------------------------------

SETTINGS = settings(
    max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
season_days = st.dates(min_value=date(1995, 11, 20), max_value=date(2000, 1, 5)).filter(
    lambda d: d.month in (11, 12, 1)
)


@SETTINGS
@given(
    day=season_days,
    channel=st.sampled_from(["ktvu", "disney", "disney-movies", "movie-two", "nick"]),
    seed=st.integers(0, 1000),
)
def test_aggressive_days_keep_the_invariants(
    make_catalog: MakeCatalog, day: date, channel: str, seed: int
) -> None:
    lib = library()
    sched = Scheduler(catalog(make_catalog), lib, seed=seed)
    holidays = sched.tagger.holidays
    slots = sched.day(channel, day)
    assert slots[0].start == at(day, 5)
    assert slots[-1].end == at(day + timedelta(days=1), 5)
    for a, b in itertools.pairwise(slots):
        assert a.end == b.start
    by_path = {p.path: p for eps in lib.episodes.values() for p in eps}
    by_path.update({m.path: m for m in lib.movies.values()})
    for s in slots:
        local = s.start.astimezone(NY).date()
        if s.kind in ("episode", "movie"):
            assert s.air_date is not None and s.air_date <= local
            assert s.path is not None and s.seconds == by_path[s.path].seconds  # in full
        if s.holiday:
            h = holidays[s.holiday]
            # A marathon is labelled for its broadcast day, so past midnight too.
            assert in_window(h, local) or in_season(h, local) or in_window(h, day)
        if s.show in XMAS_MOVIES:
            christmas = holidays["christmas"]
            assert in_season(christmas, local) or in_season(christmas, day)
