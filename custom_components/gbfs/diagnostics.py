"""Diagnostics for the GBFS integration."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .const import CONF_URL
from .coordinator import GbfsConfigEntry, sanitize_url


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: GbfsConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    return {
        "entry": {
            # The URL can hold credentials, which a shared report must not carry
            "data": {**entry.data, CONF_URL: sanitize_url(entry.data[CONF_URL])},
            "options": dict(entry.options),
        },
        "update_interval_seconds": (
            coordinator.update_interval.total_seconds()
            if coordinator.update_interval
            else None
        ),
        "last_update_success": coordinator.last_update_success,
        "published_fields": sorted(coordinator.published_fields),
        "ebike_vehicle_types": sorted(coordinator.ebike_types),
        "station_info": coordinator.station_info,
        "station_status": coordinator.raw_status,
    }
