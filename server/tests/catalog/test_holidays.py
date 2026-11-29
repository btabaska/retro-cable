from datetime import date
from pathlib import Path

import pytest

from retro_cable.catalog import load_catalog
from retro_cable.catalog.holidays import Tagger, holiday_date, mode_for, season, window
from retro_cable.catalog.models import Holiday

REPO_CATALOG = Path(__file__).resolve().parents[3] / "catalog"


@pytest.fixture(scope="module")
def tagger() -> Tagger:
    return Tagger(load_catalog(REPO_CATALOG))


def holiday(tagger: Tagger, hid: str) -> Holiday:
    return tagger.holidays[hid]


def test_fixed_and_nth_weekday_dates(tagger: Tagger) -> None:
    assert holiday_date(holiday(tagger, "halloween"), 1998) == date(1998, 10, 31)
    # Fourth Thursday of November.
    assert holiday_date(holiday(tagger, "thanksgiving"), 1998) == date(1998, 11, 26)
    assert holiday_date(holiday(tagger, "thanksgiving"), 2001) == date(2001, 11, 22)


def test_last_weekday_rule() -> None:
    memorial = Holiday.model_validate(
        {
            "id": "memorial-day",
            "name": "Memorial Day",
            "rule": {"type": "nth_weekday", "n": -1, "weekday": "monday", "month": 5},
            "window_days": 1,
            "strength": "low",
            "default_mode": "off",
        }
    )
    assert holiday_date(memorial, 1998) == date(1998, 5, 25)
    assert holiday_date(memorial, 2004) == date(2004, 5, 31)


def test_halloween_window_is_the_seven_days_up_to_it(tagger: Tagger) -> None:
    # Oct 31 1998 was a Saturday; window_days 7 gives Oct 25-31.
    assert window(holiday(tagger, "halloween"), 1998) == (date(1998, 10, 25), date(1998, 10, 31))
    # The season is the whole month up to the holiday.
    assert season(holiday(tagger, "halloween"), 1998) == (date(1998, 10, 1), date(1998, 10, 31))


def test_christmas_is_aggressive_from_nov_28_to_dec_26(tagger: Tagger) -> None:
    # Brandon, Nov 28 2026: "wall to wall christmas movies and tv episodes starting now".
    christmas = holiday(tagger, "christmas")
    assert christmas.intensity == "aggressive"
    assert window(christmas, 2003) == (date(2003, 11, 28), date(2003, 12, 26))
    assert season(christmas, 2003) == (date(2003, 11, 28), date(2003, 12, 26))
    assert window(christmas, 1996) == (date(1996, 11, 28), date(1996, 12, 26))


@pytest.mark.parametrize(
    "title",
    [
        "Santa Baby",
        "Snowglobe",
        "Holiday in Handcuffs",
        "Like Father, Like Santa",
        "Snow",
        "Snow 2: Brain Freeze",
        "The Ghosts of Christmas Eve",
    ],
)
def test_christmas_movies_the_keywords_miss_are_tagged(tagger: Tagger, title: str) -> None:
    assert "christmas" in tagger.tags("x", "movie", title)


def test_calendar_on_a_date(tagger: Tagger) -> None:
    oct31 = tagger.on(date(1998, 10, 31))
    assert [h.id for h in oct31.window] == ["halloween"]
    assert tagger.on(date(1998, 10, 10)).window == ()
    assert "halloween" in tagger.on(date(1998, 10, 10)).season
    assert tagger.on(date(1998, 11, 5)).window == ()
    assert "halloween" not in tagger.on(date(1998, 11, 5)).season


def test_channel_modes(tagger: Tagger) -> None:
    stpat = holiday(tagger, "st-patricks")
    assert mode_for(stpat, "disney") == "on"
    assert mode_for(stpat, "ktvu") == "specials_only"
    assert mode_for(holiday(tagger, "halloween"), "ktvu") == "on"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Treehouse of Horror IX", {"halloween"}),
        ("Halloween Spook-tacular", {"halloween"}),
        ("It's the Great Pumpkin, Charlie Brown", {"halloween"}),
        ("A Charlie Brown Christmas", {"christmas"}),
        ("Marge Be Not Proud", set()),
        ("Santa Barbara Blues", set()),
        ("A Charlie Brown Thanksgiving", {"thanksgiving"}),
        ("Be My Valentine, Charlie Brown", {"valentines"}),
        ("Leprechaun's Gold", {"st-patricks"}),
    ],
)
def test_keyword_tags(tagger: Tagger, title: str, expected: set[str]) -> None:
    assert tagger.keyword_tags(title) == expected


def test_movies_tag_from_their_title_and_tagged_items(tagger: Tagger) -> None:
    assert tagger.tags("halloweentown", "movie", "Halloweentown") == {"halloween"}
    # Under Wraps has no keyword; holidays.yaml lists it.
    assert tagger.tags("under-wraps", "movie", "Under Wraps") == {"halloween"}
    assert tagger.tags("the-luck-of-the-irish", "movie", "The Luck of the Irish") == {"st-patricks"}
    assert tagger.tags("brink", "movie", "Brink!") == frozenset()


def test_overrides_replace_the_tagger(make_catalog: object) -> None:
    from collections.abc import Callable

    make: Callable[..., Path] = make_catalog  # type: ignore[assignment]
    catalog = load_catalog(
        make(
            overrides="""
            shows:
              - show: the-simpsons
                holiday_tags:
                  S10E04: [halloween]
                  S8E1: []
            """
        )
    )
    t = Tagger(catalog)
    assert t.tags("the-simpsons", "episode", "The Simpsons", "Episode 4", 10, 4) == {"halloween"}
    # An empty list untags an episode the keywords would tag.
    assert t.tags("the-simpsons", "episode", "The Simpsons", "Treehouse of Horror VII", 8, 1) == (
        frozenset()
    )


def test_seasonal_items(tagger: Tagger) -> None:
    assert tagger.is_seasonal("halloweentown", "movie", "Halloweentown", {"halloween"})
    assert not tagger.is_seasonal("brink", "movie", "Brink!", set())
    # Peanuts specials are marked seasonal in overrides.yaml; a regular show's holiday episode
    # is not seasonal (Treehouse of Horror reruns aired all year).
    assert tagger.is_seasonal(
        "peanuts-holiday-specials", "episode", "Peanuts holiday specials", {"christmas"}
    )
    assert not tagger.is_seasonal("the-simpsons", "episode", "The Simpsons", {"halloween"})


# --- descriptions (Nov 11 2026) ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        # Real descriptions whose titles carry no keyword.
        ("It's Halloween night and the kids meet a boy who thinks his house is haunted.",
         {"halloween"}),
        ("Feeling sorry for Ralph, Lisa sends him a Valentine card.", {"valentines"}),
        ("As Valentine's Day approaches, Bender's romance with the ship puts the crew at risk.",
         {"valentines"}),
        ("Cartman decides to bring Christmas to the Iraqis.", {"christmas"}),
        ("The Titans' Fourth of July festivities are interrupted.", {"independence-day"}),
        # Names and characters are not the holiday.
        ("Lisa's teacher, ex-child star Vicki Valentine, specializes in tap.", set()),
        ("Cartman swears he's seen a leprechaun.", set()),
        ("", set()),
    ],
)  # fmt: skip
def test_an_episode_is_tagged_from_its_description_too(
    tagger: Tagger, description: str, expected: set[str]
) -> None:
    got = tagger.tags("s", "episode", "Some Show", "An Ordinary Title", 1, 1, description)
    assert got == expected


def test_a_movie_is_never_tagged_from_its_description(tagger: Tagger) -> None:
    """A tagged movie airs only in its holiday's season; a passing mention in its blurb
    would take it off the air most of the year."""
    blurb = "A boy wishes for snow on the first day of Christmas break."
    assert tagger.tags("brink", "movie", "Brink!", summary=blurb) == frozenset()


def test_overrides_still_win_over_a_description(make_catalog: object) -> None:
    from collections.abc import Callable

    make: Callable[..., Path] = make_catalog  # type: ignore[assignment]
    catalog = load_catalog(
        make(overrides="shows:\n  - show: the-simpsons\n    holiday_tags:\n      S8E1: []\n")
    )
    t = Tagger(catalog)
    got = t.tags("the-simpsons", "episode", "The Simpsons", "x", 8, 1, "It's Christmas Eve.")
    assert got == frozenset()


def test_keyword_matches_are_remembered_across_rebuilds() -> None:
    """The scheduler builds a new Tagger on every rebuild (any database change), and scanning
    thousands of descriptions each time cost the mini half a second per rebuild (Nov 11 2026).
    The same text under the same holiday words is matched once."""
    from retro_cable.catalog.holidays import _matches

    catalog = load_catalog(REPO_CATALOG)
    text = "A brand new description about a snow day that nobody has tagged before, 7d1e."
    Tagger(catalog).tags("s", "episode", "Show", "Title", 1, 1, text)
    before = _matches.cache_info()
    assert Tagger(catalog).tags("s", "episode", "Show", "Title", 1, 1, text) == frozenset()
    after = _matches.cache_info()
    assert after.hits >= before.hits + 2 and after.misses == before.misses  # title and text
