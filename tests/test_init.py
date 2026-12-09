"""Tests for GBFS entry setup, unload and station device removal."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.gbfs.const import CONF_STATIONS, DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component

from .conftest import (
    MALFORMED_FEEDS,
    FeedError,
    FeedOverride,
    FeedText,
    load_json_fixture,
    mock_v2_feeds,
    mock_v3_feeds,
)


@pytest.mark.parametrize(
    ("station_status", "message"),
    [
        (FeedError(500), "station_status.json: 500"),
        (FeedText("{not json", content_type="application/json"), "Invalid JSON in"),
        (FeedText("[]", content_type="application/json"), "Unexpected response in"),
    ],
    ids=["http_500", "invalid_json", "top_level_list"],
)
async def test_setup_retry_when_first_refresh_fails(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry,
    caplog,
    station_status: FeedOverride,
    message: str,
) -> None:
    """If the first station_status poll fails or is unusable, setup is retried."""
    mock_v2_feeds(aioclient_mock, overrides={"station_status": station_status})

    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    # The failure is mapped to GbfsError, not a raw exception the coordinator caught
    assert message in caplog.text
    assert "Unexpected error" not in caplog.text
    assert hass.states.get("sensor.station_alpha_bikes_available") is None


@pytest.mark.parametrize(("overrides", "message"), MALFORMED_FEEDS)
async def test_setup_retry_when_station_information_unusable(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry,
    caplog,
    overrides: dict[str, FeedOverride],
    message: str,
) -> None:
    """Malformed discovery or station metadata is a mapped error, so setup retries."""
    mock_v2_feeds(aioclient_mock, overrides=overrides)

    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert message in caplog.text
    assert "Unexpected error" not in caplog.text


@pytest.mark.parametrize("url", [7, ["x"], {"a": 1}], ids=["int", "list", "dict"])
async def test_setup_ignores_non_string_vehicle_types_url(
    hass: HomeAssistant, aioclient_mock, config_entry_v3, caplog, url: Any
) -> None:
    """An unusable URL for the optional vehicle_types feed doesn't fail setup."""
    discovery = load_json_fixture("gbfs_v3.json")
    for feed in discovery["data"]["feeds"]:
        if feed["name"] == "vehicle_types":
            feed["url"] = url
    mock_v3_feeds(aioclient_mock, overrides={"gbfs": discovery})

    assert await hass.config_entries.async_setup(config_entry_v3.entry_id)
    await hass.async_block_till_done()

    assert config_entry_v3.state is ConfigEntryState.LOADED
    assert "Unexpected error" not in caplog.text
    assert hass.states.get("sensor.station_alpha_bikes_available").state == "9"
    # Without the vehicle types, e-bikes can't be counted: no sensor
    assert hass.states.get("sensor.station_alpha_e_bikes_available") is None


async def test_setup_with_no_stations_in_feed(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """An empty station list is valid for setup: the entry loads."""
    mock_v2_feeds(
        aioclient_mock,
        overrides={"station_information": {"data": {"stations": []}}},
    )

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.station_info == {}


async def test_unload_entry(hass: HomeAssistant, mock_feeds, config_entry) -> None:
    """Unloading an entry removes its platforms; the registry entries stay."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    entity_ids = (
        "sensor.station_alpha_bikes_available",
        "binary_sensor.station_alpha_renting",
    )
    assert hass.states.get(entity_ids[0]).state == "9"

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.NOT_LOADED
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        assert state.state == STATE_UNAVAILABLE
        assert state.attributes["restored"] is True


async def test_remove_device(
    hass: HomeAssistant,
    hass_ws_client,
    mock_feeds,
    config_entry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """A station's device can be deleted once the station is unselected."""
    assert await async_setup_component(hass, "config", {})
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{config_entry.entry_id}_1"), config_entry.entry_id
    )
    assert device is not None
    client = await hass_ws_client(hass)

    # Station 1 is selected: its device would be recreated on reload
    response = await client.remove_device(device.id)
    assert not response["success"]
    assert device_registry.async_get(device.id) is not None

    # Once unselected, its entities become unavailable...
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_STATIONS: ["2"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entity_id = "sensor.station_alpha_bikes_available"
    assert hass.states.get(entity_id).state == "unavailable"

    # ...until the device is deleted, removing its entities
    response = await client.remove_device(device.id)
    assert response["success"]
    await hass.async_block_till_done()
    assert device_registry.async_get(device.id) is None
    assert entity_registry.async_get(entity_id) is None
    assert hass.states.get(entity_id) is None

    # Station 2 remains selected and active
    assert hass.states.get("sensor.station_beta_bikes_available").state == "0"


async def test_no_update_listener(
    hass: HomeAssistant, mock_feeds, config_entry
) -> None:
    """The options flow reloads the entry, so a listener would raise ValueError."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.update_listeners == []


async def test_rename_does_not_reload(
    hass: HomeAssistant, aioclient_mock, mock_feeds, config_entry
) -> None:
    """Changing the entry's title leaves it loaded as it was."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data
    requests = aioclient_mock.call_count

    hass.config_entries.async_update_entry(config_entry, title="Renamed")
    await hass.async_block_till_done()

    assert config_entry.title == "Renamed"
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data is coordinator
    assert aioclient_mock.call_count == requests


async def test_changed_stations_reload(
    hass: HomeAssistant, mock_feeds, config_entry
) -> None:
    """Saving other stations in the options flow reloads the entry with them."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data
    assert set(coordinator.data) == {"1", "2"}
    assert hass.states.get("sensor.station_gamma_bikes_available") is None

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_STATIONS: ["2", "3"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options == {CONF_STATIONS: ["2", "3"]}

    # Home Assistant reloads the entry as the options changed
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data is not coordinator
    assert set(config_entry.runtime_data.data) == {"2", "3"}
    assert hass.states.get("sensor.station_gamma_bikes_available").state == "5"
    assert hass.states.get("binary_sensor.station_gamma_renting") is not None
    assert hass.states.get("sensor.station_beta_bikes_available").state == "0"
    # Station 1's entities stay in the registry and show as unavailable
    assert hass.states.get("sensor.station_alpha_bikes_available").state == (
        STATE_UNAVAILABLE
    )


async def test_same_stations_do_not_reload(
    hass: HomeAssistant, aioclient_mock, mock_feeds, config_entry
) -> None:
    """Saving the stations already selected leaves the entry loaded as it was."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    requests = aioclient_mock.call_count
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_STATIONS: ["1", "2"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    assert config_entry.options == {CONF_STATIONS: ["1", "2"]}
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data is coordinator
    assert aioclient_mock.call_count == requests
