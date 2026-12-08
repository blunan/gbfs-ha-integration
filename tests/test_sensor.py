"""Tests for sensor and binary_sensor entities."""

from __future__ import annotations

from pytest_homeassistant.common import MockConfigEntry

from custom_components.gbfs.const import CONF_STATIONS, CONF_URL, DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util

from .conftest import DISCOVERY_PATH, load_json_fixture, mock_v2_feeds

# A second, independent system
OTHER_ORIGIN = "https://other.example.com"


async def _setup(hass: HomeAssistant, config_entry) -> None:
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()


async def test_sensor_values(hass: HomeAssistant, mock_feeds, config_entry) -> None:
    """Sensors expose values from station_status.json."""
    await _setup(hass, config_entry)

    assert hass.states.get("sensor.station_alpha_bikes_available").state == "9"
    assert hass.states.get("sensor.station_alpha_docks_available").state == "30"
    assert hass.states.get("sensor.station_alpha_bikes_disabled").state == "2"
    assert hass.states.get("sensor.station_alpha_docks_disabled").state == "1"
    # 9 / (9 + 30) * 100 = 23.1
    assert hass.states.get("sensor.station_alpha_occupancy").state == "23.1"
    assert (
        hass.states.get("sensor.station_alpha_last_reported").state
        == dt_util.utc_from_timestamp(1786131115).isoformat()
    )

    # Station out of service: 0 bikes and 0 docks → occupancy unknown
    assert hass.states.get("sensor.station_beta_bikes_available").state == "0"
    assert hass.states.get("sensor.station_beta_occupancy").state == "unknown"

    # Station 3 was not selected: its entities are not created
    assert hass.states.get("sensor.station_gamma_bikes_available") is None

    # The feed publishes no e-bike count: that sensor does not exist
    assert hass.states.get("sensor.station_alpha_e_bikes_available") is None


async def test_sensor_values_v3(
    hass: HomeAssistant, mock_feeds_v3, config_entry_v3
) -> None:
    """GBFS 3.0: renamed fields, e-bikes by vehicle type and RFC 3339 times."""
    await _setup(hass, config_entry_v3)

    assert hass.states.get("sensor.station_alpha_bikes_available").state == "9"
    # Counted by vehicle type: the e-scooter isn't an e-bike
    assert hass.states.get("sensor.station_alpha_e_bikes_available").state == "3"
    assert hass.states.get("sensor.station_alpha_bikes_disabled").state == "2"
    assert hass.states.get("sensor.station_alpha_docks_available").state == "30"
    assert hass.states.get("sensor.station_alpha_docks_disabled").state == "1"
    assert hass.states.get("sensor.station_alpha_occupancy").state == "23.1"
    assert (
        hass.states.get("sensor.station_alpha_last_reported").state
        == "2026-08-04T10:11:55+00:00"
    )
    assert hass.states.get("binary_sensor.station_alpha_renting").state == "on"
    assert hass.states.get("binary_sensor.station_alpha_returning").state == "on"

    # Empty station: no e-bikes, unknown occupancy; timestamp includes timezone offset
    assert hass.states.get("sensor.station_beta_e_bikes_available").state == "0"
    assert hass.states.get("sensor.station_beta_occupancy").state == "unknown"
    assert (
        hass.states.get("sensor.station_beta_last_reported").state
        == "2026-08-04T10:11:40+00:00"
    )
    assert hass.states.get("binary_sensor.station_beta_renting").state == "off"

    # The bikes sensor still carries the station's coordinates
    bikes = hass.states.get("sensor.station_alpha_bikes_available")
    assert bikes.attributes["latitude"] == 19.416795


async def test_bikes_sensor_exposes_location(
    hass: HomeAssistant, mock_feeds, config_entry
) -> None:
    """The bikes sensor carries lat/lon from station_information for the map card."""
    await _setup(hass, config_entry)

    bikes = hass.states.get("sensor.station_alpha_bikes_available")
    assert bikes.attributes["latitude"] == 19.416795
    assert bikes.attributes["longitude"] == -99.192508

    # Only one entity per station carries coordinates (one marker per station)
    docks = hass.states.get("sensor.station_alpha_docks_available")
    assert "latitude" not in docks.attributes


async def test_ebikes_sensor_created_when_feed_publishes_it(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """With num_ebikes_available in the feed, the entity is created."""
    mock_v2_feeds(
        aioclient_mock,
        overrides={"station_status": load_json_fixture("station_status_ebikes.json")},
    )

    await _setup(hass, config_entry)
    assert hass.states.get("sensor.station_alpha_e_bikes_available").state == "4"

    # This fixture does not publish num_bikes_disabled/num_docks_disabled:
    # conditional sensors are not created
    assert hass.states.get("sensor.station_alpha_bikes_disabled") is None
    assert hass.states.get("sensor.station_alpha_docks_disabled") is None


async def test_device_identifiers_scoped_per_entry(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Two systems that reuse station IDs get scoped devices and separate entities."""
    other_url = f"{OTHER_ORIGIN}{DISCOVERY_PATH}"
    other_status = load_json_fixture("station_status.json")
    other_status["data"]["stations"][0]["num_bikes_available"] = 4
    mock_v2_feeds(aioclient_mock)
    mock_v2_feeds(
        aioclient_mock,
        base_url=OTHER_ORIGIN,
        overrides={"station_status": other_status},
    )
    other_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Other Bikes",
        data={CONF_URL: other_url},
        options={CONF_STATIONS: ["1", "2"]},
        unique_id=other_url,
    )
    other_entry.add_to_hass(hass)

    # The first config entry setup loads the domain, which sets up both entries
    await _setup(hass, config_entry)
    assert other_entry.state is ConfigEntryState.LOADED

    entries = (config_entry, other_entry)
    devices = []
    for entry in entries:
        # The identifier format is the registry contract: changing it needs a migration
        device = device_registry.async_get_device_by_identifier(
            (DOMAIN, f"{entry.entry_id}_1"), entry.entry_id
        )
        assert device is not None
        assert device.name == "Station Alpha"
        assert device.config_entry_id == entry.entry_id
        assert device.identifiers == {(DOMAIN, f"{entry.entry_id}_1")}
        devices.append(device)
    # Sanity check: one device per entry for the shared station ID
    assert devices[0].id != devices[1].id
    assert not device_registry.async_get_devices(identifiers={(DOMAIN, "1")})
    assert {
        identifier
        for device in device_registry.devices
        for identifier in device.identifiers
    } == {
        (DOMAIN, f"{entry.entry_id}_{station_id}")
        for entry in entries
        for station_id in ("1", "2")
    }

    # Entity unique IDs are unique per platform across entries: an unscoped one
    # would collide, and Home Assistant would skip the second entry's entity
    for entry, bikes in zip(entries, ("9", "4"), strict=True):
        entity_id = entity_registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_1_bikes_available"
        )
        assert hass.states.get(entity_id).state == bikes


async def test_selected_station_missing_from_status(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """A station absent from station_status.json is unavailable, the others work."""
    status = load_json_fixture("station_status.json")
    status["data"]["stations"] = [
        station
        for station in status["data"]["stations"]
        if station["station_id"] != "2"
    ]
    mock_v2_feeds(aioclient_mock, overrides={"station_status": status})

    await _setup(hass, config_entry)

    for entity_id in (
        "sensor.station_beta_bikes_available",
        "sensor.station_beta_occupancy",
        "binary_sensor.station_beta_renting",
    ):
        assert hass.states.get(entity_id).state == STATE_UNAVAILABLE
    assert hass.states.get("sensor.station_alpha_bikes_available").state == "9"
    assert hass.states.get("binary_sensor.station_alpha_renting").state == "on"


async def test_binary_sensors(hass: HomeAssistant, mock_feeds, config_entry) -> None:
    """is_renting and is_returning are exposed as binary sensors."""
    await _setup(hass, config_entry)

    assert hass.states.get("binary_sensor.station_alpha_renting").state == "on"
    assert hass.states.get("binary_sensor.station_alpha_returning").state == "on"
    assert hass.states.get("binary_sensor.station_beta_renting").state == "off"
    assert hass.states.get("binary_sensor.station_beta_returning").state == "on"
