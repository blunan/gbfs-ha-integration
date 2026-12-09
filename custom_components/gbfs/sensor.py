"""Sensors for GBFS stations."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    ATTR_LATITUDE,
    ATTR_LONGITUDE,
    PERCENTAGE,
    EntityCategory,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType

from .const import CONF_STATIONS
from .coordinator import GbfsConfigEntry, StationStatus
from .entity import GbfsEntity

# The coordinator fetches for every entity, so entities do no I/O of their own
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class GbfsSensorEntityDescription(SensorEntityDescription):
    """Description of a GBFS sensor entity."""

    value_fn: Callable[[StationStatus], StateType | datetime]
    # Optional entities are only created if reported by at least one station
    optional: bool = False
    # Set on a single entity per station to avoid duplicate map markers
    has_location: bool = False


def _occupancy(station: StationStatus) -> float | None:
    bikes, docks = station.bikes_available, station.docks_available
    if bikes is None or docks is None or bikes + docks == 0:
        return None
    return round(bikes / (bikes + docks) * 100, 1)


SENSORS: tuple[GbfsSensorEntityDescription, ...] = (
    GbfsSensorEntityDescription(
        key="bikes_available",
        translation_key="bikes_available",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda station: station.bikes_available,
        has_location=True,
    ),
    GbfsSensorEntityDescription(
        key="ebikes_available",
        translation_key="ebikes_available",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda station: station.ebikes_available,
        # Created only if the feed reports e-bike data
        optional=True,
    ),
    GbfsSensorEntityDescription(
        key="bikes_disabled",
        translation_key="bikes_disabled",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda station: station.bikes_disabled,
        optional=True,
    ),
    GbfsSensorEntityDescription(
        key="docks_available",
        translation_key="docks_available",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda station: station.docks_available,
    ),
    GbfsSensorEntityDescription(
        key="docks_disabled",
        translation_key="docks_disabled",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda station: station.docks_disabled,
        optional=True,
    ),
    GbfsSensorEntityDescription(
        key="occupancy",
        translation_key="occupancy",
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_occupancy,
    ),
    GbfsSensorEntityDescription(
        key="last_reported",
        translation_key="last_reported",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station: station.last_reported,
    ),
)


def _reported(
    statuses: Iterable[StationStatus], description: GbfsSensorEntityDescription
) -> bool:
    """Return True if any station reports a value for this sensor."""
    return any(description.value_fn(station) is not None for station in statuses)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GbfsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up GBFS sensors for the selected stations."""
    coordinator = entry.runtime_data
    # Optional sensors depend on the whole feed, not only the selected stations,
    # which are all the coordinator parses on each poll. Parse the feed once here.
    statuses = coordinator.feed_statuses().values()
    descriptions = [
        description
        for description in SENSORS
        if not description.optional or _reported(statuses, description)
    ]
    async_add_entities(
        GbfsSensor(coordinator, station_id, description)
        for station_id in entry.options.get(CONF_STATIONS, [])
        for description in descriptions
    )


class GbfsSensor(GbfsEntity, SensorEntity):
    """Sensor entity for a GBFS station."""

    entity_description: GbfsSensorEntityDescription

    @property
    def native_value(self) -> StateType | datetime:
        return self.entity_description.value_fn(self.station_status)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return latitude and longitude coordinates for map display."""
        if not self.entity_description.has_location:
            return None
        if (location := self.coordinator.station_location(self._station_id)) is None:
            return None
        lat, lon = location
        return {ATTR_LATITUDE: lat, ATTR_LONGITUDE: lon}
