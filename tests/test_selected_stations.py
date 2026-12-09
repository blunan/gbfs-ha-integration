"""Tests that a poll parses only the selected stations and wakes entities on change."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock

import aiohttp

from custom_components.gbfs.const import CONF_STATIONS
from custom_components.gbfs.coordinator import GbfsCoordinator
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
)

from .conftest import FEED_PATH, ORIGIN, FeedError, load_json_fixture, mock_v2_feeds

STATUS_URL = f"{ORIGIN}{FEED_PATH}/station_status.json"
BIKES_1 = "sensor.station_alpha_bikes_available"
BIKES_2 = "sensor.station_beta_bikes_available"
RENTING_1 = "binary_sensor.station_alpha_renting"
SELECTED_ENTITIES = (
    BIKES_1,
    "sensor.station_alpha_occupancy",
    RENTING_1,
    BIKES_2,
    "sensor.station_beta_occupancy",
    "binary_sensor.station_beta_renting",
)


async def _setup(hass: HomeAssistant, config_entry) -> GbfsCoordinator:
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry.runtime_data


async def _poll(
    hass: HomeAssistant,
    aioclient_mock,
    coordinator: GbfsCoordinator,
    status: dict[str, Any] | FeedError,
) -> None:
    """Serve status as the next station_status.json and run one poll."""
    # The mock answers with the first matching registration, so start over
    aioclient_mock.clear_requests()
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    # One request per poll, whatever the number of stations or selected ones
    assert [str(call[1]) for call in aioclient_mock.mock_calls] == [STATUS_URL]


def _watch_writes(hass: HomeAssistant) -> list[str]:
    """Collect the entity of every state write, changed or merely reported."""
    writes: list[str] = []

    @callback
    def record(event: Event[Any]) -> None:
        writes.append(event.data["entity_id"])

    entity_ids = [
        entity_id
        for domain in ("sensor", "binary_sensor")
        for entity_id in hass.states.async_entity_ids(domain)
    ]
    async_track_state_change_event(hass, entity_ids, record)
    async_track_state_report_event(hass, entity_ids, record)
    return writes


def _station(status: dict[str, Any], station_id: str) -> dict[str, Any]:
    return next(
        station
        for station in status["data"]["stations"]
        if station["station_id"] == station_id
    )


async def test_data_holds_selected_stations_only_v3(
    hass: HomeAssistant, mock_feeds_v3, config_entry_v3
) -> None:
    """GBFS 3.0 parses only the selected stations too."""
    coordinator = await _setup(hass, config_entry_v3)

    assert set(coordinator.data) == {"1", "2"}
    assert coordinator.data["1"].ebikes_available == 3
    assert set(coordinator.feed_statuses()) == {"1", "2", "3"}


async def test_unselected_station_change_wakes_nothing(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """A poll where only an unselected station changed notifies no one."""
    mock_v2_feeds(aioclient_mock)
    coordinator = await _setup(hass, config_entry)
    listener = MagicMock()
    coordinator.async_add_listener(listener)
    writes = _watch_writes(hass)

    # Identical feed
    await _poll(
        hass, aioclient_mock, coordinator, load_json_fixture("station_status.json")
    )
    listener.assert_not_called()
    assert writes == []

    # Station 3 reports new counts and a newer time
    status = load_json_fixture("station_status.json")
    gamma = _station(status, "3")
    gamma["num_bikes_available"] = 1
    gamma["last_reported"] += 60
    await _poll(hass, aioclient_mock, coordinator, status)

    assert coordinator.last_update_success is True
    # Diagnostics still see the new record
    assert coordinator.raw_status["3"]["num_bikes_available"] == 1
    listener.assert_not_called()
    assert writes == []
    assert hass.states.get(BIKES_1).state == "9"


async def test_selected_station_change_wakes_entities(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """A poll where a selected station changed notifies listeners and updates it."""
    mock_v2_feeds(aioclient_mock)
    coordinator = await _setup(hass, config_entry)
    listener = MagicMock()
    coordinator.async_add_listener(listener)
    writes = _watch_writes(hass)

    status = load_json_fixture("station_status.json")
    _station(status, "1")["num_bikes_available"] = 7
    await _poll(hass, aioclient_mock, coordinator, status)

    listener.assert_called_once_with()
    assert hass.states.get(BIKES_1).state == "7"
    assert BIKES_1 in writes


async def test_selected_station_change_writes_all_selected_stations(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """The coordinator notifies as a whole: station 2's entities are written too."""
    mock_v2_feeds(aioclient_mock)
    coordinator = await _setup(hass, config_entry)
    writes = _watch_writes(hass)

    status = load_json_fixture("station_status.json")
    _station(status, "1")["num_bikes_available"] = 7
    await _poll(hass, aioclient_mock, coordinator, status)

    assert hass.states.get(BIKES_1).state == "7"
    assert BIKES_2 in writes
    assert hass.states.get(BIKES_2).state == "0"


async def test_optional_sensors_detected_from_unselected_station(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """An optional sensor exists if any station reports it, even an unselected one."""
    status = load_json_fixture("station_status.json")
    for station in status["data"]["stations"]:
        if station["station_id"] != "3":
            for field in ("num_bikes_disabled", "num_docks_disabled"):
                del station[field]
    _station(status, "3")["num_ebikes_available"] = 5
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})

    coordinator = await _setup(hass, config_entry)

    assert set(coordinator.data) == {"1", "2"}
    assert hass.states.get("sensor.station_alpha_e_bikes_available").state == "unknown"
    assert hass.states.get("sensor.station_beta_e_bikes_available").state == "unknown"
    # Station 3 reports bikes and docks disabled, the selected ones don't
    assert hass.states.get("sensor.station_alpha_bikes_disabled").state == "unknown"
    assert hass.states.get("sensor.station_alpha_docks_disabled").state == "unknown"
    assert hass.states.get("sensor.station_gamma_e_bikes_available") is None


async def test_optional_sensor_not_created_when_no_station_reports_it(
    hass: HomeAssistant, mock_feeds, config_entry
) -> None:
    """Detection over the whole feed doesn't create sensors for what nobody reports."""
    await _setup(hass, config_entry)

    assert hass.states.get("sensor.station_alpha_e_bikes_available") is None


async def test_failure_then_recovery_with_identical_data(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """A failed poll makes entities unavailable even if the next poll is unchanged."""
    mock_v2_feeds(aioclient_mock)
    coordinator = await _setup(hass, config_entry)
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    failure = FeedError(exc=aiohttp.ClientError("boom"))
    await _poll(hass, aioclient_mock, coordinator, failure)
    assert coordinator.last_update_success is False
    assert listener.call_count == 1
    for entity_id in SELECTED_ENTITIES:
        assert hass.states.get(entity_id).state == STATE_UNAVAILABLE

    # A second failure changes nothing, so no one is notified again
    await _poll(hass, aioclient_mock, coordinator, failure)
    assert listener.call_count == 1

    await _poll(
        hass, aioclient_mock, coordinator, load_json_fixture("station_status.json")
    )
    assert coordinator.last_update_success is True
    assert listener.call_count == 2
    assert hass.states.get(BIKES_1).state == "9"
    assert hass.states.get(RENTING_1).state == "on"
    assert hass.states.get(BIKES_2).state == "0"


async def test_selected_station_leaves_and_returns(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """A selected station missing from the feed is unavailable until it returns."""
    mock_v2_feeds(aioclient_mock)
    coordinator = await _setup(hass, config_entry)
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    status = load_json_fixture("station_status.json")
    status["data"]["stations"] = [
        station
        for station in status["data"]["stations"]
        if station["station_id"] != "2"
    ]
    await _poll(hass, aioclient_mock, coordinator, status)

    assert set(coordinator.data) == {"1"}
    listener.assert_called_once_with()
    assert hass.states.get(BIKES_2).state == STATE_UNAVAILABLE
    assert hass.states.get("binary_sensor.station_beta_renting").state == (
        STATE_UNAVAILABLE
    )
    assert hass.states.get(BIKES_1).state == "9"

    await _poll(
        hass, aioclient_mock, coordinator, load_json_fixture("station_status.json")
    )

    assert set(coordinator.data) == {"1", "2"}
    assert listener.call_count == 2
    assert hass.states.get(BIKES_2).state == "0"
    assert hass.states.get("binary_sensor.station_beta_returning").state == "on"


async def test_ttl_adjusts_interval_when_selected_stations_unchanged(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """The feed ttl still sets the poll interval on a poll that notifies no one."""
    mock_v2_feeds(aioclient_mock)
    coordinator = await _setup(hass, config_entry)
    listener = MagicMock()
    coordinator.async_add_listener(listener)
    assert coordinator.update_interval == timedelta(seconds=60)

    status = load_json_fixture("station_status.json")
    status["ttl"] = 180
    await _poll(hass, aioclient_mock, coordinator, status)
    assert coordinator.update_interval == timedelta(seconds=180)

    status["ttl"] = 20
    _station(status, "3")["num_bikes_available"] = 4
    await _poll(hass, aioclient_mock, coordinator, status)
    assert coordinator.update_interval == timedelta(seconds=60)
    listener.assert_not_called()


async def test_selection_change_reloads_with_new_data(
    hass: HomeAssistant, mock_feeds, config_entry
) -> None:
    """Selecting another station reloads the entry, and the coordinator parses it."""
    coordinator = await _setup(hass, config_entry)
    assert set(coordinator.data) == {"1", "2"}

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_STATIONS: ["2", "3"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    coordinator = config_entry.runtime_data
    assert set(coordinator.data) == {"2", "3"}
    assert hass.states.get("sensor.station_gamma_bikes_available").state == "5"


async def test_no_selection_parses_nothing(
    hass: HomeAssistant, mock_feeds, config_entry
) -> None:
    """With no station selected the poll parses none."""
    hass.config_entries.async_update_entry(config_entry, options={})
    coordinator = await _setup(hass, config_entry)

    assert coordinator.data == {}
    assert set(coordinator.raw_status) == {"1", "2", "3"}
