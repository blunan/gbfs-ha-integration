"""Tests for config entry diagnostics."""

from __future__ import annotations

import json
import math
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.gbfs.const import CONF_STATIONS, CONF_URL
from custom_components.gbfs.diagnostics import (
    _json_safe,
    async_get_config_entry_diagnostics,
)
from homeassistant.core import HomeAssistant

from .conftest import (
    GBFS_URL,
    FeedError,
    FeedOverride,
    FeedText,
    load_json_fixture,
    mock_v2_feeds,
)


async def test_diagnostics(hass: HomeAssistant, aioclient_mock, config_entry) -> None:
    """Diagnostics expose the entry config and the coordinator state."""
    status = load_json_fixture("station_status.json")
    # A field only an unselected station publishes
    status["data"]["stations"][2]["rental_methods"] = ["key"]
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)

    assert diagnostics["entry"] == {
        "data": {CONF_URL: GBFS_URL},
        "options": {CONF_STATIONS: ["1", "2"]},
    }
    assert diagnostics["update_interval_seconds"] == 60
    assert diagnostics["last_update_success"] is True
    assert "num_bikes_disabled" in diagnostics["published_fields"]
    assert diagnostics["ebike_vehicle_types"] == []
    assert diagnostics["station_info"]["1"]["name"] == "Station Alpha"
    assert diagnostics["station_status"]["1"]["num_bikes_available"] == 9

    assert set(diagnostics) == {
        "entry",
        "update_interval_seconds",
        "last_update_success",
        "published_fields",
        "ebike_vehicle_types",
        "station_info",
        "station_status",
    }
    # Whole system, not only the selected stations
    assert set(diagnostics["station_status"]) == {"1", "2", "3"}
    assert diagnostics["station_status"]["3"]["rental_methods"] == ["key"]
    assert diagnostics["published_fields"] == sorted(
        {field for station in status["data"]["stations"] for field in station}
    )
    assert "rental_methods" in diagnostics["published_fields"]


def _feed_text(feed: dict, extra: dict) -> FeedText:
    """A feed body that carries the non-finite numbers the stdlib parser accepts.

    json.dumps writes NaN, Infinity and -Infinity as bare literals; 1e400 is
    a number literal that overflows to inf.
    """
    feed["data"]["stations"][0].update(extra)
    text = json.dumps(feed).replace('"__1e400__"', "1e400")
    return FeedText(text, "application/json")


async def test_diagnostics_is_valid_json_with_non_finite_numbers(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """NaN and infinities are written as text, so the download is valid JSON.

    The feed parser accepts them and Home Assistant's download view writes a
    bare NaN or Infinity, which RFC 8259 doesn't allow.
    """
    info = load_json_fixture("station_information.json")
    status = load_json_fixture("station_status.json")
    mock_v2_feeds(
        aioclient_mock,
        overrides={
            "station_information": _feed_text(
                info, {"x_nan": math.nan, "x_nested": {"a": [math.inf, 1.5]}}
            ),
            "station_status": _feed_text(
                status,
                {
                    "x_inf": math.inf,
                    "x_neg_inf": -math.inf,
                    "x_overflow": "__1e400__",
                    "x_list": [math.nan, {"deep": -math.inf}, 2**70, 0.1],
                },
            ),
        },
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)

    # Strict: raises ValueError for any NaN or infinity left in the payload
    json.dumps(diagnostics, allow_nan=False)
    station_info = diagnostics["station_info"]["1"]
    assert station_info["x_nan"] == "NaN"
    assert station_info["x_nested"] == {"a": ["Infinity", 1.5]}
    station_status = diagnostics["station_status"]["1"]
    assert station_status["x_inf"] == "Infinity"
    assert station_status["x_neg_inf"] == "-Infinity"
    assert station_status["x_overflow"] == "Infinity"
    # Integers beyond 64 bits and ordinary floats stay as they were
    assert station_status["x_list"] == ["NaN", {"deep": "-Infinity"}, 2**70, 0.1]
    assert station_status["num_bikes_available"] == 9

    # The coordinator's own data is untouched
    assert math.isnan(coordinator.station_info["1"]["x_nan"])
    assert coordinator.station_info["1"]["x_nested"]["a"][0] == math.inf
    raw = coordinator.raw_status["1"]
    assert raw["x_inf"] == math.inf
    assert raw["x_neg_inf"] == -math.inf
    assert raw["x_overflow"] == math.inf
    assert math.isnan(raw["x_list"][0])
    assert raw["x_list"][1]["deep"] == -math.inf


def test_json_safe_copies_without_recursing() -> None:
    """Nesting the parser accepts, beyond what json.dumps or recursion handles."""
    depth = 47_000
    deep: object = [math.nan]
    for _ in range(depth):
        deep = [deep]
    source = {"a": deep, "b": 1}

    copy = _json_safe(source)

    node = copy["a"]
    for _ in range(depth):
        node = node[0]
    assert node == ["NaN"]
    assert copy["b"] == 1
    assert copy is not source
    # The source keeps its NaN
    node = source["a"]
    for _ in range(depth):
        node = node[0]
    assert math.isnan(node[0])


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (math.nan, "NaN"),
        (math.inf, "Infinity"),
        (-math.inf, "-Infinity"),
        (1.5, 1.5),
        (2**70, 2**70),
        ("NaN", "NaN"),
        (None, None),
        ({}, {}),
        ([], []),
    ],
)
def test_json_safe_scalars_and_empty_containers(value: Any, expected: Any) -> None:
    """A scalar root works, and empty containers and ordinary values pass through."""
    assert _json_safe(value) == expected


def test_json_safe_keeps_key_order() -> None:
    """Keys come out in the order the feed gave them, at every level."""
    copy = _json_safe({"b": 1, "a": {"z": 1, "y": math.nan, "x": []}})

    assert list(copy) == ["b", "a"]
    assert list(copy["a"]) == ["z", "y", "x"]


@pytest.mark.parametrize(
    "next_poll",
    [
        pytest.param({"ttl": 180, "extra": "x_new_field"}, id="new_data"),
        pytest.param(FeedError(), id="failure"),
    ],
)
async def test_diagnostics_come_from_one_poll(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry,
    next_poll: dict[str, Any] | FeedError,
) -> None:
    """A poll that ends while the copy waits for a worker doesn't leak into the report.

    The report must show the poll the copy was taken from: its station data,
    published fields, interval and success flag.
    """
    mock_v2_feeds(aioclient_mock)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data
    assert coordinator.update_interval is not None
    assert coordinator.update_interval.total_seconds() == 60

    if isinstance(next_poll, FeedError):
        override: FeedOverride = next_poll
    else:
        status = load_json_fixture("station_status.json")
        status["ttl"] = next_poll["ttl"]
        status["data"]["stations"][0][next_poll["extra"]] = 1
        override = status
    run_job = hass.async_add_executor_job

    # The poll ends before the job starts, so a job that reads the coordinator
    # itself, or a value read after the await, both show the new poll
    async def poll_then_job(target, *args):
        aioclient_mock.clear_requests()
        mock_v2_feeds(aioclient_mock, overrides={"station_status": override})
        await coordinator.async_refresh()
        return await run_job(target, *args)

    with patch.object(hass, "async_add_executor_job", poll_then_job):
        diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)

    # The poll did end during the report, and the coordinator moved on
    if isinstance(next_poll, FeedError):
        assert coordinator.last_update_success is False
    else:
        assert next_poll["extra"] in coordinator.raw_status["1"]
        assert coordinator.update_interval.total_seconds() == 180
    # The report is all from the poll before it
    assert diagnostics["update_interval_seconds"] == 60
    assert diagnostics["last_update_success"] is True
    assert "x_new_field" not in diagnostics["published_fields"]
    assert "x_new_field" not in diagnostics["station_status"]["1"]
