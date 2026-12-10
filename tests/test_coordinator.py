"""Tests of the coordinator and GBFS feed auto-discovery."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
import math
from typing import Any

import aiohttp
import pytest

from custom_components.gbfs.const import CannotConnect, InvalidFeed
from custom_components.gbfs.coordinator import (
    StationStatus,
    _as_bool,
    _count,
    async_fetch_stations,
    ebike_type_ids,
    localized_text,
    parse_timestamp,
    published_fields,
    resolve_feeds,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant

from .conftest import (
    FEED_BASE_V3,
    FEEDS_V2,
    GBFS_URL,
    GBFS_URL_V3,
    MALFORMED_FEEDS,
    UNUSABLE_STATION_LISTS,
    FeedError,
    FeedOverride,
    FeedText,
    load_json_fixture,
    mock_v2_feeds,
    mock_v3_feeds,
)

NAMES = [
    {"text": "Station Alpha", "language": "en"},
    {"text": "Estación Alfa", "language": "es"},
]


def test_resolve_feeds_by_language() -> None:
    """GBFS 1.x/2.x: selects the requested language block."""
    discovery = load_json_fixture("gbfs.json")

    feeds = resolve_feeds(discovery, "es", GBFS_URL)
    assert feeds["station_status"].startswith("https://gbfs.example.com/gbfs/es/")

    feeds = resolve_feeds(discovery, "en-US", GBFS_URL)
    assert feeds["station_status"].startswith("https://gbfs.example.com/gbfs/en/")

    # Language not published: falls back to first available
    feeds = resolve_feeds(discovery, "fr", GBFS_URL)
    assert "station_status" in feeds


def test_resolve_feeds_v3() -> None:
    """GBFS 3.0: flat data.feeds, no languages."""
    feeds = resolve_feeds(load_json_fixture("gbfs_v3.json"), "es", GBFS_URL_V3)
    assert feeds["station_status"] == f"{FEED_BASE_V3}/station_status.json"
    assert feeds["vehicle_types"] == f"{FEED_BASE_V3}/vehicle_types.json"


def _discovery(*languages: str) -> dict[str, Any]:
    """A GBFS 2.x gbfs.json whose station_status URL names its language."""
    return {
        "data": {
            lang: {
                "feeds": [
                    {
                        "name": name,
                        "url": f"https://gbfs.example.com/{lang}/{name}.json",
                    }
                    for name in ("station_information", "station_status")
                ]
            }
            for lang in languages
        }
    }


@pytest.mark.parametrize(
    ("languages", "language", "expected"),
    [
        # The exact tag beats an earlier feed with the same primary subtag
        (("pt-PT", "pt-BR"), "pt-BR", "pt-BR"),
        (("zh-Hant", "zh-Hans"), "zh-Hans", "zh-Hans"),
        (("pt-PT", "pt-BR"), "pt-br", "pt-BR"),
        # No exact tag: the first feed with the same primary subtag
        (("en", "es-MX"), "es", "es-MX"),
        (("pt-PT", "pt-BR"), "pt-AO", "pt-PT"),
        (("en", "es"), "es-MX", "es"),
        # Unknown or missing language: the first feed
        (("en", "es"), "fr", "en"),
        (("en", "es"), None, "en"),
    ],
)
def test_resolve_feeds_language_match(
    languages: tuple[str, ...], language: str | None, expected: str
) -> None:
    """GBFS 1.x/2.x: exact tag, then primary subtag, then the first feed set."""
    feeds = resolve_feeds(_discovery(*languages), language, GBFS_URL)
    assert (
        feeds["station_status"]
        == f"https://gbfs.example.com/{expected}/station_status.json"
    )


@pytest.mark.parametrize(
    ("languages", "language", "expected"),
    [
        (("pt-PT", "pt-BR"), "pt-BR", "pt-BR"),
        (("zh-Hant", "zh-Hans"), "zh-Hans", "zh-Hans"),
        (("en", "es-MX"), "es", "es-MX"),
        (("en", "es"), "es-MX", "es"),
        (("en", "es"), "fr", "en"),
    ],
)
def test_localized_text_language_match(
    languages: tuple[str, ...], language: str, expected: str
) -> None:
    """GBFS 3.0: translations match the same way as GBFS 2.x feed sets."""
    value = [{"language": lang, "text": lang} for lang in languages]
    assert localized_text(value, language) == expected


def test_resolve_feeds_invalid() -> None:
    """Invalid structures raise InvalidFeed."""
    with pytest.raises(InvalidFeed):
        resolve_feeds({"hello": "world"}, None, GBFS_URL)
    with pytest.raises(InvalidFeed):
        resolve_feeds({"data": {"en": {"feeds": []}}}, None, GBFS_URL)
    # Missing station_status
    with pytest.raises(InvalidFeed):
        resolve_feeds(
            {
                "data": {
                    "feeds": [
                        {
                            "name": "station_information",
                            "url": "https://gbfs.example.com/si.json",
                        }
                    ]
                }
            },
            None,
            GBFS_URL,
        )


@pytest.mark.parametrize("data", [[], "x", 7, None], ids=["list", "str", "int", "null"])
def test_resolve_feeds_data_is_not_an_object(data: Any) -> None:
    """A `data` that isn't an object is an invalid feed, not an AttributeError."""
    with pytest.raises(InvalidFeed, match="does not contain the 'data' key"):
        resolve_feeds({"data": data}, "en", GBFS_URL)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param({}, id="no_languages"),
        pytest.param({"en": {}}, id="language_without_feeds"),
        pytest.param({"en": {"feeds": None}}, id="feeds_null"),
        pytest.param({"en": {"feeds": {"name": "station_status"}}}, id="feeds_object"),
        pytest.param({"en": "x", "es": None}, id="languages_not_objects"),
    ],
)
def test_resolve_feeds_without_a_feed_list(data: dict[str, Any]) -> None:
    """No language block with a list of feeds is an invalid feed, not a KeyError."""
    with pytest.raises(InvalidFeed, match="does not contain any feed list"):
        resolve_feeds({"data": data}, "en", GBFS_URL)


def test_resolve_feeds_skips_language_blocks_without_feeds() -> None:
    """A block that isn't a feed list doesn't hide the one that is."""
    discovery = _discovery("es")
    discovery["data"] = {"en": {}, "fr": "x", **discovery["data"]}

    feeds = resolve_feeds(discovery, "en", GBFS_URL)

    assert feeds["station_status"] == "https://gbfs.example.com/es/station_status.json"


@pytest.mark.parametrize(
    ("value", "language", "expected"),
    [
        # GBFS 1.x/2.x: plain text regardless of language
        ("Station Alpha", "es", "Station Alpha"),
        # GBFS 3.0: the translation matching the primary language subtag
        (NAMES, "es", "Estación Alfa"),
        (NAMES, "es-MX", "Estación Alfa"),
        (NAMES, "en", "Station Alpha"),
        # No matching translation, or no language: the first one
        (NAMES, "fr", "Station Alpha"),
        (NAMES, None, "Station Alpha"),
        # Nothing usable
        ([], "en", None),
        ([{"language": "en"}], "en", None),
        (None, "en", None),
        (42, "en", None),
    ],
)
def test_localized_text(value: Any, language: str | None, expected: str | None) -> None:
    """Plain GBFS strings and 3.0 translations resolve to one text."""
    assert localized_text(value, language) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # GBFS 1.x/2.x: POSIX seconds
        (1786131115, datetime(2026, 8, 7, 19, 31, 55, tzinfo=UTC)),
        # GBFS 3.0: RFC 3339, with Z or an offset, and optional fractions
        ("2026-08-04T10:11:55Z", datetime(2026, 8, 4, 10, 11, 55, tzinfo=UTC)),
        ("2026-08-04T12:11:40+02:00", datetime(2026, 8, 4, 10, 11, 40, tzinfo=UTC)),
        ("2026-11-03T19:57:09.338Z", datetime(2026, 11, 3, 19, 57, 9, 338000, UTC)),
        # Without an offset the time is ambiguous; garbage is ignored
        ("2026-08-04T10:11:55", None),
        ("yesterday", None),
        (None, None),
    ],
)
def test_parse_timestamp(value: Any, expected: datetime | None) -> None:
    """Timestamps of every GBFS version become aware datetimes."""
    assert parse_timestamp(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        # Milliseconds: out of the datetime range, not a valid second count
        1765000000000,
        1e23,
        10**30,
        float("inf"),
        float("-inf"),
        float("nan"),
        "2026-02-30T00:00:00Z",
        "2026-08-04T10:11:55",
        "9999-12-31T23:59:59-05:00",
        "",
        "x",
        [],
        {},
    ],
)
def test_parse_timestamp_rejects(value: Any) -> None:
    """Values that aren't a timestamp give None and never raise."""
    assert parse_timestamp(value) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0),
        (7, 7),
        (10**12, 10**12),
        (2.0**53, 2**53),
        (2**53, 2**53),
        (2**53 + 1, None),
        (1e23, None),
        (1e308, None),
        (10**30, None),
        ("0", None),
        ("5", None),
        (-1, None),
        (True, None),
        (False, None),
        (5.5, None),
        (2.5, None),
        (300.5, None),
        (5.0, 5),
        (300.0, 300),
        (0.0, 0),
        (-1.0, None),
        (-0.5, None),
        (-5, None),
        (10**14, 10**14),
        ("x", None),
        ("300", None),
        (float("inf"), None),
        (float("nan"), None),
        (None, None),
        ([], None),
        ({}, None),
    ],
)
def test_count(value: Any, expected: int | None) -> None:
    """Only a whole number from 0 to 2**53 (not a bool) is a count."""
    assert _count(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        (False, False),
        (1, True),
        (0, False),
        ("true", None),
        ("false", None),
        ("1", None),
        ("x", None),
        (2, None),
        (-1, None),
        (1.0, None),
        (1e23, None),
        (1765000000000, None),
        (None, None),
        ([], None),
        ({}, None),
    ],
)
def test_as_bool(value: Any, expected: bool | None) -> None:
    """Booleans and the GBFS 1.x integers 0 and 1 map; anything else is None."""
    assert _as_bool(value) is expected


def test_station_status_alternate_fields() -> None:
    """An invalid primary field falls through to the alternate field."""
    record = {
        "num_bikes_available": "x",
        "num_vehicles_available": 4,
        "num_bikes_disabled": None,
        "num_vehicles_disabled": 2,
    }
    status = StationStatus.from_feed(record, set())
    assert status.bikes_available == 4
    assert status.bikes_disabled == 2

    # A valid primary field wins
    status = StationStatus.from_feed({**record, "num_bikes_available": 9}, set())
    assert status.bikes_available == 9

    # Neither valid: unknown
    both_bad = {"num_bikes_available": -1, "num_vehicles_available": True}
    assert StationStatus.from_feed(both_bad, set()).bikes_available is None


def test_station_status_invalid_values_are_none() -> None:
    """A hostile value in any field gives None for that field only."""
    record = {
        "num_bikes_available": "5",
        "num_bikes_disabled": -3,
        "num_docks_available": True,
        "num_docks_disabled": 5.5,
        "num_ebikes_available": [],
        "is_renting": "false",
        "is_returning": 2,
        "last_reported": 1765000000000,
    }
    assert StationStatus.from_feed(record, set()) == StationStatus()


def test_ebikes_fall_back_when_direct_count_invalid() -> None:
    """num_ebikes_available wins only when it's a valid count."""
    counts = [
        {"vehicle_type_id": "classic", "count": 5},
        {"vehicle_type_id": "ebike", "count": 3},
    ]
    record = {"vehicle_types_available": counts}
    for direct in ("x", -1, True, 2.5, None, []):
        status = StationStatus.from_feed(
            {**record, "num_ebikes_available": direct}, {"ebike"}
        )
        assert status.ebikes_available == 3
    # A valid zero is a real count
    status = StationStatus.from_feed({**record, "num_ebikes_available": 0}, {"ebike"})
    assert status.ebikes_available == 0
    # Invalid direct count and no usable breakdown: unknown
    assert (
        StationStatus.from_feed(
            {"num_ebikes_available": "x"}, {"ebike"}
        ).ebikes_available
        is None
    )
    assert (
        StationStatus.from_feed(
            {**record, "num_ebikes_available": "x"}, set()
        ).ebikes_available
        is None
    )


def _ebikes(counts: list[Any]) -> int | None:
    """E-bikes from a vehicle_types_available breakdown alone."""
    record = {"vehicle_types_available": counts}
    return StationStatus.from_feed(record, {"ebike"}).ebikes_available


def test_ebikes_sum_counts_of_ebike_types() -> None:
    counts = [
        {"vehicle_type_id": "classic", "count": 5},
        {"vehicle_type_id": "ebike", "count": 3},
        {"vehicle_type_id": "ebike", "count": 4.0},
    ]
    assert _ebikes(counts) == 7
    assert _ebikes([{"vehicle_type_id": "ebike", "count": 0}]) == 0
    # Exactly the bound is still exact
    assert _ebikes([{"vehicle_type_id": "ebike", "count": 2**53}]) == 2**53


def test_ebikes_without_ebike_entries_are_zero() -> None:
    """A breakdown of other types, or an empty one, says there are no e-bikes."""
    assert _ebikes([{"vehicle_type_id": "classic", "count": 5}]) == 0
    assert _ebikes([]) == 0


@pytest.mark.parametrize("bad", ["bad", -1, True, 2.5, None, 2**53 + 2, math.nan])
def test_ebikes_with_invalid_count_are_unknown(bad: Any) -> None:
    """An invalid e-bike count gives unknown, not a sum that undercounts."""
    only_bad = [{"vehicle_type_id": "ebike", "count": bad}]
    assert _ebikes(only_bad) is None
    mixed = [
        {"vehicle_type_id": "ebike", "count": 3},
        {"vehicle_type_id": "ebike", "count": bad},
        {"vehicle_type_id": "ebike", "count": 4},
    ]
    assert _ebikes(mixed) is None
    # Another type's invalid count, a non-dict item and a missing count don't
    # matter unless the entry is an e-bike one
    ignored = [
        {"vehicle_type_id": "classic", "count": bad},
        "x",
        None,
        {"vehicle_type_id": "ebike", "count": 3},
    ]
    assert _ebikes(ignored) == 3
    missing = [{"vehicle_type_id": "ebike"}]
    assert _ebikes(missing) is None


def test_ebikes_sum_above_the_bound_is_unknown() -> None:
    """Each count is valid, but the total passes 2**53, where floats lose digits."""
    counts = [
        {"vehicle_type_id": "ebike", "count": 2**53},
        {"vehicle_type_id": "ebike", "count": 1},
    ]
    assert _ebikes(counts) is None
    two = [{"vehicle_type_id": "ebike", "count": 2**53}] * 2
    assert _ebikes(two) is None


def test_ebikes_direct_count_still_wins_over_invalid_breakdown() -> None:
    record = {
        "num_ebikes_available": 2,
        "vehicle_types_available": [{"vehicle_type_id": "ebike", "count": "bad"}],
    }
    assert StationStatus.from_feed(record, {"ebike"}).ebikes_available == 2


@pytest.mark.parametrize(
    "type_id", [None, ["ebike"], {"id": "ebike"}, True, False, 1.5]
)
def test_vehicle_type_id_skipped(type_id: Any) -> None:
    """A vehicle_type_id that isn't a string or int is skipped, not stringified."""
    types = {
        "data": {
            "vehicle_types": [
                {
                    "vehicle_type_id": type_id,
                    "form_factor": "bicycle",
                    "propulsion_type": "electric_assist",
                },
                {
                    "vehicle_type_id": "ebike",
                    "form_factor": "bicycle",
                    "propulsion_type": "electric_assist",
                },
            ]
        }
    }
    assert ebike_type_ids(types) == {"ebike"}

    # The sum skips the same entries, even if str(type_id) is a published ID
    record = {
        "vehicle_types_available": [
            {"vehicle_type_id": type_id, "count": 4},
            {"vehicle_type_id": "ebike", "count": 3},
        ]
    }
    status = StationStatus.from_feed(record, {"ebike", "None", "True", "False"})
    assert status.ebikes_available == 3


def test_vehicle_type_id_int_matches() -> None:
    """An int ID is a valid type ID and matches its counts."""
    types = {
        "data": {
            "vehicle_types": [
                {
                    "vehicle_type_id": 7,
                    "form_factor": "bicycle",
                    "propulsion_type": "electric",
                }
            ]
        }
    }
    ids = ebike_type_ids(types)
    assert ids == {"7"}
    record = {"vehicle_types_available": [{"vehicle_type_id": 7, "count": 2}]}
    assert StationStatus.from_feed(record, ids).ebikes_available == 2


@pytest.mark.parametrize("bad", [["bicycle"], {"a": 1}, 5, None, True])
@pytest.mark.parametrize("field", ["form_factor", "propulsion_type"])
def test_ebike_type_ids_unhashable_fields(field: str, bad: Any) -> None:
    """A non-string form_factor or propulsion_type is skipped, never raises."""
    entry = {
        "vehicle_type_id": "x",
        "form_factor": "bicycle",
        "propulsion_type": "electric_assist",
        field: bad,
    }
    valid = "bicycle" if field == "form_factor" else "electric_assist"
    good = {**entry, "vehicle_type_id": "ebike", field: valid}
    assert ebike_type_ids({"data": {"vehicle_types": [entry, good]}}) == {"ebike"}


@pytest.mark.parametrize(
    "value",
    ["2026-08-04T12:11:40+02:00", "2026-08-04T05:11:40-05:00", "2026-08-04T10:11:40Z"],
)
def test_parse_timestamp_is_utc(value: str) -> None:
    """RFC 3339 times are returned in UTC, not in the feed's offset."""
    parsed = parse_timestamp(value)
    assert parsed == datetime(2026, 8, 4, 10, 11, 40, tzinfo=UTC)
    assert parsed.utcoffset() == timedelta(0)


def _vehicle_types(*types: Any) -> dict[str, Any]:
    return {"data": {"vehicle_types": list(types)}}


def test_ebike_type_ids_skips_entries_that_are_not_objects() -> None:
    """A list entry that isn't an object is skipped, and the others still count."""
    ebike = {
        "vehicle_type_id": "ebike",
        "form_factor": "bicycle",
        "propulsion_type": "electric_assist",
    }

    assert ebike_type_ids(_vehicle_types("x", None, 5, [ebike], ebike)) == {"ebike"}


@pytest.mark.parametrize(
    ("form_factor", "propulsion", "is_ebike"),
    [
        ("bicycle", "electric_assist", True),
        ("bicycle", "electric", True),
        ("cargo_bicycle", "electric_assist", True),
        ("cargo_bicycle", "electric", True),
        ("bicycle", "human", False),
        ("cargo_bicycle", "human", False),
        ("bicycle", "combustion", False),
        ("scooter_standing", "electric", False),
        ("moped", "electric_assist", False),
    ],
)
def test_ebike_type_ids_need_a_bicycle_form_and_electric_propulsion(
    form_factor: str, propulsion: str, is_ebike: bool
) -> None:
    types = _vehicle_types(
        {
            "vehicle_type_id": "type",
            "form_factor": form_factor,
            "propulsion_type": propulsion,
        }
    )

    assert ebike_type_ids(types) == ({"type"} if is_ebike else set())


def test_ebikes_inferred_from_a_cargo_bicycle_type() -> None:
    """An electric cargo bike counts as an e-bike, with the other types left out."""
    types = _vehicle_types(
        {
            "vehicle_type_id": "cargo",
            "form_factor": "cargo_bicycle",
            "propulsion_type": "electric_assist",
        },
        {
            "vehicle_type_id": "classic",
            "form_factor": "bicycle",
            "propulsion_type": "human",
        },
    )
    record = {
        "vehicle_types_available": [
            {"vehicle_type_id": "cargo", "count": 2},
            {"vehicle_type_id": "classic", "count": 5},
        ]
    }

    status = StationStatus.from_feed(record, ebike_type_ids(types))

    assert status.ebikes_available == 2


def test_ebike_type_ids() -> None:
    """E-bikes are electric bicycles: e-scooters and classic bikes don't count."""
    assert ebike_type_ids(load_json_fixture("vehicle_types_v3.json")) == {"ebike"}
    assert ebike_type_ids({}) == set()
    assert ebike_type_ids({"data": {"vehicle_types": "nope"}}) == set()


def test_station_status_same_across_versions() -> None:
    """A GBFS 2.x station and its 3.0 equivalent parse to identical status."""
    v2 = {
        "station_id": "1",
        "num_bikes_available": 9,
        "num_ebikes_available": 3,
        "num_bikes_disabled": 2,
        "num_docks_available": 30,
        "num_docks_disabled": 1,
        "is_renting": 1,
        "is_returning": 0,
        "last_reported": 1786131115,
    }
    v3 = {
        "station_id": "1",
        "num_vehicles_available": 9,
        "num_vehicles_disabled": 2,
        "num_docks_available": 30,
        "num_docks_disabled": 1,
        "vehicle_types_available": [
            {"vehicle_type_id": "classic", "count": 6},
            {"vehicle_type_id": "ebike", "count": 3},
        ],
        "is_renting": True,
        "is_returning": False,
        "last_reported": "2026-08-07T19:31:55Z",
    }
    expected = StationStatus(
        bikes_available=9,
        ebikes_available=3,
        bikes_disabled=2,
        docks_available=30,
        docks_disabled=1,
        is_renting=True,
        is_returning=False,
        last_reported=datetime(2026, 8, 7, 19, 31, 55, tzinfo=UTC),
    )
    assert StationStatus.from_feed(v2, set()) == expected
    assert StationStatus.from_feed(v3, {"ebike"}) == expected

    # num_ebikes_available wins over counting by vehicle type
    with_both = {**v3, "num_ebikes_available": 4}
    assert StationStatus.from_feed(with_both, {"ebike"}) == replace(
        expected, ebikes_available=4
    )
    # Without e-bike vehicle types, e-bikes are unknown
    assert StationStatus.from_feed(v3, set()).ebikes_available is None


def test_station_status_parses_equal() -> None:
    """Two parses of one record are equal, so an unchanged poll is detected."""
    v2 = {
        "station_id": "1",
        "num_bikes_available": 9,
        "num_docks_available": 30,
        "is_renting": 1,
        "last_reported": 1786131115,
    }
    v3 = {
        "station_id": "1",
        "num_vehicles_available": 9,
        "vehicle_types_available": [{"vehicle_type_id": "ebike", "count": 3}],
        "is_renting": True,
        "last_reported": "2026-08-07T19:31:55.250Z",
    }
    for record, ebike_types in ((v2, set()), (v3, {"ebike"})):
        first = StationStatus.from_feed(record, ebike_types)
        second = StationStatus.from_feed(dict(record), ebike_types)
        assert first is not second
        assert first.last_reported is not second.last_reported
        assert first == second
    assert StationStatus.from_feed(v2, set()) != StationStatus.from_feed(
        {**v2, "last_reported": 1786131116}, set()
    )


async def test_coordinator_setup(hass: HomeAssistant, mock_feeds, config_entry) -> None:
    """First refresh discovers feeds, loads names, and polls status."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = config_entry.runtime_data
    # Only the selected stations are parsed; the raw feed keeps every station
    assert set(coordinator.data) == {"1", "2"}
    assert coordinator.data["1"].bikes_available == 9
    assert set(coordinator.raw_status) == {"1", "2", "3"}
    assert coordinator.raw_status["1"]["num_bikes_available"] == 9
    assert coordinator.station_name("1") == "Station Alpha"
    fields = published_fields(coordinator.raw_status)
    assert "num_ebikes_available" not in fields
    assert "num_bikes_disabled" in fields
    # The feed has no vehicle types
    assert coordinator.ebike_types == set()
    # Feed ttl (10s) is less than default interval: stays at 60s
    assert coordinator.update_interval == timedelta(seconds=60)


async def test_coordinator_setup_v3(
    hass: HomeAssistant, mock_feeds_v3, config_entry_v3
) -> None:
    """GBFS 3.0: vehicle types, translated names and renamed fields."""
    assert await hass.config_entries.async_setup(config_entry_v3.entry_id)
    await hass.async_block_till_done()

    coordinator = config_entry_v3.runtime_data
    assert coordinator.ebike_types == {"ebike"}
    assert coordinator.data["1"].bikes_available == 9
    assert coordinator.data["1"].ebikes_available == 3
    assert coordinator.station_name("1") == "Station Alpha"
    # Only published in Spanish: falls back to it
    assert coordinator.station_name("3") == "Estación Gamma"


async def test_coordinator_vehicle_types_unavailable(
    hass: HomeAssistant, aioclient_mock, config_entry_v3, caplog
) -> None:
    """vehicle_types.json is optional: if it fails, the entry loads without it."""
    mock_v3_feeds(aioclient_mock, overrides={"vehicle_types": FeedError(500)})

    assert await hass.config_entries.async_setup(config_entry_v3.entry_id)
    await hass.async_block_till_done()

    coordinator = config_entry_v3.runtime_data
    assert coordinator.ebike_types == set()
    assert coordinator.data["1"].ebikes_available is None
    assert "Not counting e-bikes by vehicle type" in caplog.text
    assert hass.states.get("sensor.station_alpha_e_bikes_available") is None
    assert hass.states.get("sensor.station_alpha_bikes_available").state == "9"


async def test_coordinator_respects_larger_ttl(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """If feed ttl is greater than 60s, the interval respects it."""
    status = load_json_fixture("station_status.json")
    status["ttl"] = 180
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = config_entry.runtime_data
    assert coordinator.update_interval == timedelta(seconds=180)


async def test_feeds_served_as_text_plain(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """Some feeds serve JSON as text/plain: every feed still parses."""
    mock_v2_feeds(
        aioclient_mock,
        overrides={
            feed: FeedText(json.dumps(load_json_fixture(f"{feed}.json")))
            for feed in FEEDS_V2
        },
    )

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.station_name("1") == "Station Alpha"
    assert hass.states.get("sensor.station_alpha_bikes_available").state == "9"


async def test_poll_skips_unusable_status_records(
    hass: HomeAssistant, aioclient_mock, config_entry, caplog
) -> None:
    """Records that aren't objects or have no station_id don't break the others."""
    status = load_json_fixture("station_status.json")
    stations = status["data"]["stations"]
    status["data"]["stations"] = [
        "x",
        None,
        {"num_bikes_available": 3},
        *stations[:2],
        [stations[2]],
        7,
        stations[2],
    ]
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = config_entry.runtime_data
    assert config_entry.state is ConfigEntryState.LOADED
    assert coordinator.last_update_success is True
    assert "Unexpected error" not in caplog.text
    assert set(coordinator.raw_status) == {"1", "2", "3"}
    assert set(coordinator.data) == {"1", "2"}
    for name, (entity_id, expected) in STATION_ALPHA_V2.items():
        assert hass.states.get(entity_id).state == expected, name
    for entity_id, expected in STATION_BETA_V2.items():
        assert hass.states.get(entity_id).state == expected, entity_id


async def test_integer_station_ids_match_text_selection(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """A feed that writes station_id as a number still matches the stored "1"."""
    feeds = {
        feed: load_json_fixture(f"{feed}.json")
        for feed in ("station_information", "station_status")
    }
    for payload in feeds.values():
        for station in payload["data"]["stations"]:
            station["station_id"] = int(station["station_id"])
    mock_v2_feeds(aioclient_mock, overrides=feeds)

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = config_entry.runtime_data
    assert set(coordinator.station_info) == {"1", "2", "3"}
    assert coordinator.station_name("1") == "Station Alpha"
    assert set(coordinator.raw_status) == {"1", "2", "3"}
    assert set(coordinator.data) == {"1", "2"}
    for name, (entity_id, expected) in STATION_ALPHA_V2.items():
        assert hass.states.get(entity_id).state == expected, name


async def test_fetch_stations_skips_unusable_records(
    fetch_session: aiohttp.ClientSession, aioclient_mock
) -> None:
    """station_information records that aren't objects or lack an ID are dropped."""
    information = load_json_fixture("station_information.json")
    stations = information["data"]["stations"]
    information["data"]["stations"] = ["x", None, {"name": "No ID"}, *stations, 5]
    mock_v2_feeds(aioclient_mock, overrides={"station_information": information})

    _, records = await async_fetch_stations(fetch_session, GBFS_URL, "en")

    assert records == stations


@pytest.mark.parametrize(("overrides", "message"), MALFORMED_FEEDS)
async def test_fetch_stations_rejects_malformed_feed(
    fetch_session: aiohttp.ClientSession,
    aioclient_mock,
    overrides: dict[str, FeedOverride],
    message: str,
) -> None:
    """Every malformed payload is InvalidFeed, never a raw KeyError or TypeError.

    The flows and setup only map this error, so they keep one case each.
    """
    mock_v2_feeds(aioclient_mock, overrides=overrides)

    with pytest.raises(InvalidFeed) as err:
        await async_fetch_stations(fetch_session, GBFS_URL, "en")
    assert message in str(err.value)


@pytest.mark.parametrize("overrides", UNUSABLE_STATION_LISTS)
async def test_fetch_stations_unusable_list_is_empty(
    fetch_session: aiohttp.ClientSession,
    aioclient_mock,
    overrides: dict[str, FeedOverride],
) -> None:
    """A list with no usable record is valid here; the flows reject the empty result."""
    mock_v2_feeds(aioclient_mock, overrides=overrides)

    feeds, records = await async_fetch_stations(fetch_session, GBFS_URL, "en")

    assert records == []
    assert "station_status" in feeds


@pytest.mark.parametrize("feed", ["gbfs", "station_information"])
async def test_fetch_stations_unreachable_feed_is_cannot_connect(
    fetch_session: aiohttp.ClientSession, aioclient_mock, feed: str
) -> None:
    """A failed request for either feed is CannotConnect."""
    mock_v2_feeds(aioclient_mock, overrides={feed: FeedError(exc=TimeoutError())})

    with pytest.raises(CannotConnect):
        await async_fetch_stations(fetch_session, GBFS_URL, "en")


async def test_coordinator_update_failed(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """A failed poll makes the entities unavailable; the next good poll restores them."""
    mock_v2_feeds(aioclient_mock)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = config_entry.runtime_data
    assert coordinator.last_update_success is True
    bikes = "sensor.station_alpha_bikes_available"
    renting = "binary_sensor.station_alpha_renting"
    assert hass.states.get(bikes).state == "9"
    assert hass.states.get(renting).state == "on"

    # The mock answers with the first matching registration, so start over
    aioclient_mock.clear_requests()
    mock_v2_feeds(
        aioclient_mock,
        overrides={"station_status": FeedError(exc=aiohttp.ClientError("boom"))},
    )
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.last_update_success is False
    assert hass.states.get(bikes).state == STATE_UNAVAILABLE
    assert hass.states.get(renting).state == STATE_UNAVAILABLE
    assert hass.states.get("sensor.station_beta_bikes_available").state == (
        STATE_UNAVAILABLE
    )

    status = load_json_fixture("station_status.json")
    status["data"]["stations"][0]["num_bikes_available"] = 7
    aioclient_mock.clear_requests()
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.last_update_success is True
    assert hass.states.get(bikes).state == "7"
    assert hass.states.get(renting).state == "on"


STATION_ALPHA_V2 = {
    # field: (entity, state with the fixture's value)
    "num_bikes_available": ("sensor.station_alpha_bikes_available", "9"),
    "num_bikes_disabled": ("sensor.station_alpha_bikes_disabled", "2"),
    "num_docks_available": ("sensor.station_alpha_docks_available", "30"),
    "num_docks_disabled": ("sensor.station_alpha_docks_disabled", "1"),
    "is_renting": ("binary_sensor.station_alpha_renting", "on"),
    "is_returning": ("binary_sensor.station_alpha_returning", "on"),
    "last_reported": (
        "sensor.station_alpha_last_reported",
        datetime(2026, 8, 7, 19, 31, 55, tzinfo=UTC).isoformat(),
    ),
}
STATION_BETA_V2 = {
    "sensor.station_beta_bikes_available": "0",
    "sensor.station_beta_docks_available": "0",
    "sensor.station_beta_bikes_disabled": "0",
    "sensor.station_beta_docks_disabled": "0",
    "sensor.station_beta_occupancy": "unknown",
    "binary_sensor.station_beta_renting": "off",
    "binary_sensor.station_beta_returning": "on",
    "sensor.station_beta_last_reported": datetime(
        2026, 8, 7, 19, 31, 40, tzinfo=UTC
    ).isoformat(),
}

# Hostile values per field type. Every value runs through StationStatus.from_feed
# below; hass setup runs HOSTILE_END_TO_END only: one value per field type shows
# that a bad value on one station leaves the poll and the other sensors intact.
COUNT_VALUES = ["x", "5", [], {}, True, -1, 2.5, -1.0]
BOOL_VALUES = ["x", "false", "true", [], {}, -1, 2, 1e23, 1765000000000]
TIMESTAMP_VALUES = [
    "x",
    [],
    {},
    True,
    1e23,
    1765000000000,
    "2026-02-30T00:00:00Z",
]
# GBFS field -> StationStatus attribute, for the fields that take each type
COUNT_ATTRIBUTES = {
    "num_bikes_available": "bikes_available",
    "num_bikes_disabled": "bikes_disabled",
    "num_docks_available": "docks_available",
    "num_docks_disabled": "docks_disabled",
}
BOOL_ATTRIBUTES = {"is_renting": "is_renting", "is_returning": "is_returning"}
POLL_CASES = [
    *((field, value) for field in COUNT_ATTRIBUTES for value in COUNT_VALUES),
    *((field, value) for field in BOOL_ATTRIBUTES for value in BOOL_VALUES),
    *(("last_reported", value) for value in TIMESTAMP_VALUES),
]
HOSTILE_END_TO_END = [
    pytest.param("num_bikes_available", "x", id="count"),
    pytest.param("is_renting", "false", id="boolean"),
    pytest.param("last_reported", 1765000000000, id="timestamp"),
]

V2_RECORD = {
    "station_id": "1",
    "num_bikes_available": 9,
    "num_bikes_disabled": 2,
    "num_docks_available": 30,
    "num_docks_disabled": 1,
    "is_renting": 1,
    "is_returning": 1,
    "last_reported": 1786131115,
}
V2_STATUS = StationStatus(
    bikes_available=9,
    bikes_disabled=2,
    docks_available=30,
    docks_disabled=1,
    is_renting=True,
    is_returning=True,
    last_reported=datetime(2026, 8, 7, 19, 31, 55, tzinfo=UTC),
)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param(field, value, id=f"{field}-{value!r}")
        for field, value in POLL_CASES
    ],
)
def test_station_status_hostile_value_is_unknown_for_that_field_only(
    field: str, value: Any
) -> None:
    """A bad value gives None for its field and leaves the others as they were."""
    assert StationStatus.from_feed(V2_RECORD, set()) == V2_STATUS

    attribute = (COUNT_ATTRIBUTES | BOOL_ATTRIBUTES).get(field, field)
    parsed = StationStatus.from_feed({**V2_RECORD, field: value}, set())

    assert parsed == replace(V2_STATUS, **{attribute: None})


@pytest.mark.parametrize(("field", "value"), HOSTILE_END_TO_END)
async def test_poll_survives_hostile_station_value(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry,
    caplog,
    field: str,
    value: Any,
) -> None:
    """A bad value on one station leaves the poll, its other sensors and the rest intact."""
    status = load_json_fixture("station_status.json")
    status["data"]["stations"][0][field] = value
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.last_update_success is True
    assert "Unexpected error" not in caplog.text

    for name, (entity_id, expected) in STATION_ALPHA_V2.items():
        state = hass.states.get(entity_id).state
        assert state == ("unknown" if name == field else expected), entity_id
    # Derived from the counts: unknown when the bikes count is bad (the docks
    # case is in test_sensor.py::test_occupancy)
    occupancy = hass.states.get("sensor.station_alpha_occupancy").state
    assert occupancy == ("unknown" if field == "num_bikes_available" else "23.1")
    for entity_id, expected in STATION_BETA_V2.items():
        assert hass.states.get(entity_id).state == expected, entity_id


@pytest.mark.parametrize("field", ["num_ebikes_available", "num_bikes_available"])
async def test_poll_ebikes_direct_count_invalid(
    hass: HomeAssistant, aioclient_mock, config_entry, caplog, field: str
) -> None:
    """An invalid direct e-bike count on one station is unknown, others are kept."""
    status = load_json_fixture("station_status_ebikes.json")
    status["data"]["stations"][0][field] = "x"
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert "Unexpected error" not in caplog.text
    ebikes = hass.states.get("sensor.station_alpha_e_bikes_available").state
    assert ebikes == ("unknown" if field == "num_ebikes_available" else "4")
    assert hass.states.get("sensor.station_beta_e_bikes_available").state == "0"
    bikes = hass.states.get("sensor.station_alpha_bikes_available").state
    assert bikes == ("9" if field == "num_ebikes_available" else "unknown")


async def test_poll_unselected_station_millisecond_epoch(
    hass: HomeAssistant, aioclient_mock, config_entry, caplog
) -> None:
    """A millisecond epoch on an unselected station doesn't affect the selected ones."""
    status = load_json_fixture("station_status.json")
    status["data"]["stations"][2]["last_reported"] = 1765000000000
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert "Unexpected error" not in caplog.text
    coordinator = config_entry.runtime_data
    assert "3" not in coordinator.data
    assert coordinator.raw_status["3"]["last_reported"] == 1765000000000
    assert coordinator.feed_statuses()["3"].last_reported is None
    for name, (entity_id, expected) in STATION_ALPHA_V2.items():
        assert hass.states.get(entity_id).state == expected, name
    for entity_id, expected in STATION_BETA_V2.items():
        assert hass.states.get(entity_id).state == expected, entity_id


V3_BAD_COUNTS = ["x", [], {}, True, -1, 2.5, -1.0]
# (vehicle_types_available, e-bikes). An e-bike entry with an invalid count makes
# the sum unknown, since a partial sum would undercount. Other bad entries add
# nothing, and a non-list breakdown is unknown.
V3_BREAKDOWNS = [
    pytest.param("x", None, id="text"),
    pytest.param({}, None, id="object"),
    pytest.param(True, None, id="bool"),
    pytest.param(["x", 5, None, [], True], 0, id="junk_entries"),
    pytest.param([{"vehicle_type_id": None, "count": 3}], 0, id="id_none"),
    pytest.param([{"vehicle_type_id": ["ebike"], "count": 3}], 0, id="id_list"),
    pytest.param([{"vehicle_type_id": {"id": "ebike"}, "count": 3}], 0, id="id_dict"),
    pytest.param([{"vehicle_type_id": True, "count": 3}], 0, id="id_bool"),
    pytest.param([{"vehicle_type_id": "ebike", "count": "3"}], None, id="count_text"),
    pytest.param(
        [{"vehicle_type_id": "ebike", "count": -3}], None, id="count_negative"
    ),
    pytest.param([{"vehicle_type_id": "ebike", "count": True}], None, id="count_bool"),
    pytest.param([{"vehicle_type_id": "ebike", "count": -1.0}], None, id="count_float"),
    # Whole-number floats too large to sum: unknown, never an overflow
    pytest.param(
        [
            {"vehicle_type_id": "ebike", "count": 1e308},
            {"vehicle_type_id": "ebike", "count": 1e308},
        ],
        None,
        id="count_overflow",
    ),
    pytest.param([{"vehicle_type_id": "ebike"}], None, id="count_missing"),
]
# One breakdown per outcome end to end: not a list, junk entries, a bad count
V3_BREAKDOWNS_END_TO_END = [
    pytest.param("x", "unknown", id="not_a_list"),
    pytest.param(["x", 5, None, [], True], "0", id="junk_entries"),
    pytest.param(
        [{"vehicle_type_id": "ebike", "count": -3}], "unknown", id="invalid_count"
    ),
]

V3_RECORD = {
    "station_id": "1",
    "num_vehicles_available": 9,
    "num_vehicles_disabled": 2,
    "num_docks_available": 30,
    "num_docks_disabled": 1,
    "vehicle_types_available": [
        {"vehicle_type_id": "classic", "count": 5},
        {"vehicle_type_id": "ebike", "count": 3},
        {"vehicle_type_id": "escooter", "count": 1},
    ],
    "is_renting": True,
    "is_returning": True,
    "last_reported": "2026-08-04T10:11:55Z",
}
V3_STATUS = StationStatus(
    bikes_available=9,
    ebikes_available=3,
    bikes_disabled=2,
    docks_available=30,
    docks_disabled=1,
    is_renting=True,
    is_returning=True,
    last_reported=datetime(2026, 8, 4, 10, 11, 55, tzinfo=UTC),
)


@pytest.mark.parametrize("field", ["num_vehicles_available", "num_vehicles_disabled"])
@pytest.mark.parametrize("value", V3_BAD_COUNTS)
def test_station_status_v3_hostile_count_is_unknown_for_that_field_only(
    field: str, value: Any
) -> None:
    assert StationStatus.from_feed(V3_RECORD, {"ebike"}) == V3_STATUS

    attribute = (
        "bikes_available" if field == "num_vehicles_available" else "bikes_disabled"
    )
    parsed = StationStatus.from_feed({**V3_RECORD, field: value}, {"ebike"})

    assert parsed == replace(V3_STATUS, **{attribute: None})


@pytest.mark.parametrize(("value", "ebikes"), V3_BREAKDOWNS)
def test_station_status_v3_hostile_breakdown_only_changes_ebikes(
    value: Any, ebikes: int | None
) -> None:
    record = {**V3_RECORD, "vehicle_types_available": value}

    parsed = StationStatus.from_feed(record, {"ebike"})

    assert parsed == replace(V3_STATUS, ebikes_available=ebikes)


async def _setup_v3_with_station_value(
    hass: HomeAssistant, aioclient_mock, config_entry_v3, caplog, field: str, value: Any
) -> None:
    """Set up GBFS 3.0 with a value on station 1 and check nothing broke around it."""
    status = load_json_fixture("station_status_v3.json")
    status["data"]["stations"][0][field] = value
    mock_v3_feeds(aioclient_mock, overrides={"station_status": status})

    assert await hass.config_entries.async_setup(config_entry_v3.entry_id)
    await hass.async_block_till_done()

    assert config_entry_v3.state is ConfigEntryState.LOADED
    assert config_entry_v3.runtime_data.last_update_success is True
    # Home Assistant logs this when a state write overflows
    assert "Unexpected error updating listener" not in caplog.text
    assert "Unexpected error" not in caplog.text
    # The other stations are untouched
    state = hass.states.get
    assert state("sensor.station_beta_bikes_available").state == "0"
    assert state("sensor.station_beta_e_bikes_available").state == "0"


async def test_poll_survives_hostile_station_count_v3(
    hass: HomeAssistant, aioclient_mock, config_entry_v3, caplog
) -> None:
    """GBFS 3.0: a bad renamed count on one station leaves its other sensors intact."""
    await _setup_v3_with_station_value(
        hass, aioclient_mock, config_entry_v3, caplog, "num_vehicles_available", "x"
    )

    state = hass.states.get
    assert state("sensor.station_alpha_bikes_available").state == "unknown"
    assert state("sensor.station_alpha_bikes_disabled").state == "2"
    assert state("sensor.station_alpha_docks_available").state == "30"
    assert state("binary_sensor.station_alpha_renting").state == "on"
    assert state("sensor.station_alpha_e_bikes_available").state == "3"


@pytest.mark.parametrize(("value", "ebikes"), V3_BREAKDOWNS_END_TO_END)
async def test_poll_survives_hostile_type_breakdown_v3(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry_v3,
    caplog,
    value: Any,
    ebikes: str,
) -> None:
    """GBFS 3.0: a bad type breakdown changes only the e-bikes of its station."""
    await _setup_v3_with_station_value(
        hass, aioclient_mock, config_entry_v3, caplog, "vehicle_types_available", value
    )

    state = hass.states.get
    assert state("sensor.station_alpha_e_bikes_available").state == ebikes
    assert state("sensor.station_alpha_bikes_available").state == "9"
    assert state("sensor.station_alpha_bikes_disabled").state == "2"
    assert state("sensor.station_alpha_docks_available").state == "30"
    assert state("binary_sensor.station_alpha_renting").state == "on"


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        pytest.param("form_factor", ["bicycle"], id="form_factor"),
        pytest.param("propulsion_type", {"a": 1}, id="propulsion_type"),
    ],
)
async def test_setup_survives_bad_vehicle_type_fields(
    hass: HomeAssistant, aioclient_mock, config_entry_v3, caplog, field: str, bad: Any
) -> None:
    """An unhashable or non-string vehicle type field doesn't fail setup."""
    types = load_json_fixture("vehicle_types_v3.json")
    types["data"]["vehicle_types"].append(
        {
            "vehicle_type_id": "bad",
            "form_factor": "bicycle",
            "propulsion_type": "electric_assist",
            field: bad,
        }
    )
    types["data"]["vehicle_types"].append(
        {
            "vehicle_type_id": ["x"],
            "form_factor": "bicycle",
            "propulsion_type": "electric",
        }
    )
    mock_v3_feeds(aioclient_mock, overrides={"vehicle_types": types})

    assert await hass.config_entries.async_setup(config_entry_v3.entry_id)
    await hass.async_block_till_done()

    assert config_entry_v3.state is ConfigEntryState.LOADED
    assert "Unexpected error" not in caplog.text
    assert config_entry_v3.runtime_data.ebike_types == {"ebike"}
    assert hass.states.get("sensor.station_alpha_e_bikes_available").state == "3"


@pytest.mark.parametrize(
    ("ttl", "expected"),
    [
        (299, 299),
        (300, 300),
        (300.0, 300),
        (301, 300),
        (900, 300),
        (30, 60),
        # Without the floor, a zero ttl would poll back to back
        (0, 60),
        # Valid but absurd: capped, and never an overflow
        (10**14, 300),
    ],
)
async def test_ttl_clamped(
    hass: HomeAssistant, aioclient_mock, config_entry, ttl: Any, expected: int
) -> None:
    """A valid ttl sets the interval, clamped between 60 and 300 seconds."""
    status = load_json_fixture("station_status.json")
    status["ttl"] = ttl
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.update_interval == timedelta(seconds=expected)


@pytest.mark.parametrize("ttl", [True, -5, 300.5])
async def test_invalid_ttl_keeps_interval(
    hass: HomeAssistant, aioclient_mock, config_entry, caplog, ttl: Any
) -> None:
    """An invalid ttl leaves the interval as the previous poll set it.

    test_count has every invalid type. These three stay end to end because a
    plain number check in place of _count at this call site accepts each: a bool
    is an int, and a negative or fractional number is still a number.
    """
    status = load_json_fixture("station_status.json")
    status["ttl"] = 180
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data
    assert coordinator.update_interval == timedelta(seconds=180)

    status["ttl"] = ttl
    aioclient_mock.clear_requests()
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is True
    assert coordinator.update_interval == timedelta(seconds=180)
    assert "Unexpected error" not in caplog.text


async def test_zero_ttl_returns_to_the_default_interval(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """A ttl of 0 is a valid ttl: the floor applies, so a longer interval ends."""
    status = load_json_fixture("station_status.json")
    status["ttl"] = 300
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data
    assert coordinator.update_interval == timedelta(seconds=300)

    status["ttl"] = 0
    aioclient_mock.clear_requests()
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.update_interval == timedelta(seconds=60)


async def test_poll_whole_number_float_counts(
    hass: HomeAssistant, aioclient_mock, config_entry, caplog
) -> None:
    """Counts written as 5.0 by some serializers are real counts."""
    status = load_json_fixture("station_status.json")
    station = status["data"]["stations"][0]
    station.update(
        num_bikes_available=5.0,
        num_bikes_disabled=0.0,
        num_docks_available=15.0,
        num_docks_disabled=1.0,
    )
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert "Unexpected error" not in caplog.text
    state = hass.states.get
    assert state("sensor.station_alpha_bikes_available").state == "5"
    assert state("sensor.station_alpha_bikes_disabled").state == "0"
    assert state("sensor.station_alpha_docks_available").state == "15"
    assert state("sensor.station_alpha_docks_disabled").state == "1"
    # 5 / (5 + 15) * 100
    assert state("sensor.station_alpha_occupancy").state == "25.0"


async def test_disabled_sensor_not_created_when_only_invalid(
    hass: HomeAssistant, aioclient_mock, config_entry, caplog
) -> None:
    """A field published only in an invalid form counts as not published."""
    status = load_json_fixture("station_status.json")
    for station in status["data"]["stations"]:
        station["num_bikes_disabled"] = "x"
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert "Unexpected error" not in caplog.text
    assert hass.states.get("sensor.station_alpha_bikes_disabled") is None
    assert hass.states.get("sensor.station_beta_bikes_disabled") is None
    assert hass.states.get("sensor.station_alpha_bikes_available").state == "9"
    assert hass.states.get("sensor.station_alpha_docks_disabled").state == "1"
    assert hass.states.get("sensor.station_alpha_occupancy").state == "23.1"


async def test_disabled_sensor_not_created_when_only_invalid_v3(
    hass: HomeAssistant, aioclient_mock, config_entry_v3, caplog
) -> None:
    """GBFS 3.0: the same rule for num_vehicles_disabled."""
    status = load_json_fixture("station_status_v3.json")
    for station in status["data"]["stations"]:
        station["num_vehicles_disabled"] = "x"
    mock_v3_feeds(aioclient_mock, overrides={"station_status": status})

    assert await hass.config_entries.async_setup(config_entry_v3.entry_id)
    await hass.async_block_till_done()

    assert config_entry_v3.state is ConfigEntryState.LOADED
    assert "Unexpected error" not in caplog.text
    assert hass.states.get("sensor.station_alpha_bikes_disabled") is None
    assert hass.states.get("sensor.station_beta_bikes_disabled") is None
    assert hass.states.get("sensor.station_alpha_bikes_available").state == "9"
    assert hass.states.get("sensor.station_alpha_e_bikes_available").state == "3"
