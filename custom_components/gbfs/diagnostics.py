"""Diagnostics for the GBFS integration."""

from __future__ import annotations

import math
from typing import Any

from homeassistant.core import HomeAssistant

from .const import CONF_URL
from .coordinator import GbfsConfigEntry, published_fields, sanitize_url


def _scalar(value: Any) -> Any:
    """Return a non-finite float as the text "NaN", "Infinity" or "-Infinity"."""
    if isinstance(value, float) and not math.isfinite(value):
        if math.isnan(value):
            return "NaN"
        return "Infinity" if value > 0 else "-Infinity"
    return value


def _json_safe(value: Any) -> Any:
    """Copy parsed feed JSON, with each non-finite float written as text.

    The feed parser accepts NaN, Infinity and numbers such as 1e400 (inf), and the
    diagnostics download writes them as bare literals, which aren't valid JSON
    (RFC 8259) and which many tools reject. Walks without recursion, since the
    parser accepts nesting that json.dumps or a recursive copy can't take.
    """
    if not isinstance(value, (dict, list)):
        return _scalar(value)
    root = type(value)()
    pending = [(value, root)]
    while pending:
        source, target = pending.pop()
        for key, item in (
            source.items() if isinstance(source, dict) else enumerate(source)
        ):
            if isinstance(item, (dict, list)):
                child = type(item)()
                pending.append((item, child))
            else:
                child = _scalar(item)
            if isinstance(target, dict):
                target[key] = child
            else:
                target.append(child)
    return root


def _copy_feed(
    station_info: dict[str, dict[str, Any]], raw_status: dict[str, dict[str, Any]]
) -> tuple[Any, Any]:
    """Copy both feed dicts; runs in a worker thread, so it never sees the coordinator."""
    return _json_safe(station_info), _json_safe(raw_status)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: GbfsConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    # Read every value here, before the await: a poll can finish while the executor
    # job runs, and a report must come from one poll. The coordinator
    # replaces station_info and raw_status by assignment and never changes them in
    # place, so the references taken here stay as they were and a worker thread can
    # copy them. A big feed takes a while to walk.
    station_info = coordinator.station_info
    raw_status = coordinator.raw_status
    update_interval = coordinator.update_interval
    last_update_success = coordinator.last_update_success
    fields = published_fields(raw_status)
    ebike_types = coordinator.ebike_types
    # The URL can hold credentials, which a shared report must not carry
    data = {**entry.data, CONF_URL: sanitize_url(entry.data[CONF_URL])}
    options = dict(entry.options)
    station_info_copy, station_status_copy = await hass.async_add_executor_job(
        _copy_feed, station_info, raw_status
    )
    return {
        "entry": {"data": data, "options": options},
        "update_interval_seconds": (
            update_interval.total_seconds() if update_interval else None
        ),
        "last_update_success": last_update_success,
        "published_fields": sorted(fields),
        "ebike_vehicle_types": sorted(ebike_types),
        "station_info": station_info_copy,
        "station_status": station_status_copy,
    }
