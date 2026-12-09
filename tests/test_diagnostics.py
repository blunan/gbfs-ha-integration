"""Tests for config entry diagnostics."""

from __future__ import annotations

from custom_components.gbfs.const import CONF_STATIONS, CONF_URL
from custom_components.gbfs.diagnostics import async_get_config_entry_diagnostics
from homeassistant.core import HomeAssistant

from .conftest import GBFS_URL, load_json_fixture, mock_v2_feeds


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
