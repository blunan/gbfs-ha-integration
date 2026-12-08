"""DataUpdateCoordinator for GBFS bike-share feeds."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import logging
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_URL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    FEED_STATION_INFORMATION,
    FEED_STATION_STATUS,
    FEED_VEHICLE_TYPES,
    MAX_SCAN_INTERVAL,
    CannotConnect,
    GbfsError,
    InvalidFeed,
)

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)

# Vehicle types (GBFS 2.1+) categorized as e-bikes
EBIKE_FORM_FACTORS = frozenset({"bicycle", "cargo_bicycle"})
EBIKE_PROPULSION_TYPES = frozenset({"electric_assist", "electric"})

# The largest integer a float holds exactly, so sums of counts stay finite
MAX_COUNT = 2**53

type GbfsConfigEntry = ConfigEntry[GbfsCoordinator]


async def async_fetch_json(session: aiohttp.ClientSession, url: str) -> dict[str, Any]:
    """Download and parse JSON from a feed URL."""
    try:
        async with session.get(url, timeout=REQUEST_TIMEOUT) as resp:
            resp.raise_for_status()
            # Set content_type=None because some feeds return JSON as text/plain
            data = await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError) as err:
        raise CannotConnect(f"Error querying {url}: {err}") from err
    except ValueError as err:
        raise InvalidFeed(f"Invalid JSON in {url}") from err
    if not isinstance(data, dict):
        raise InvalidFeed(f"Unexpected response in {url}")
    return data


async def async_fetch_stations(
    session: aiohttp.ClientSession, url: str, language: str | None
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Fetch the feed list and the usable station_information records.

    Records that aren't dicts or have no station_id are dropped. An empty result
    is valid here: callers decide what it means. Raises only CannotConnect or
    InvalidFeed, so a malformed payload never escapes as a raw KeyError or
    TypeError.
    """
    discovery = await async_fetch_json(session, url)
    feeds = resolve_feeds(discovery, language)

    info = await async_fetch_json(session, feeds[FEED_STATION_INFORMATION])
    try:
        stations = info["data"]["stations"]
        if not isinstance(stations, list):
            raise TypeError("'stations' is not a list")
    except (KeyError, TypeError) as err:
        raise InvalidFeed(f"Malformed station_information.json: {err}") from err
    return feeds, [
        station
        for station in stations
        if isinstance(station, dict) and "station_id" in station
    ]


def _pick_language[T](items: Iterable[tuple[Any, T]], language: str | None) -> T | None:
    """Select the item for the requested language, or the first item.

    Prefers the exact tag (case-insensitive), then the primary subtag, so `pt-BR`
    picks `pt-BR` over an earlier `pt-PT`. Items whose tag isn't a string never
    match.
    """
    items = list(items)
    if not items:
        return None
    if language:
        wanted = language.lower()
        tagged = [(lang.lower(), item) for lang, item in items if isinstance(lang, str)]
        for lang, item in tagged:
            if lang == wanted:
                return item
        primary = wanted.split("-")[0]
        for lang, item in tagged:
            if lang.split("-")[0] == primary:
                return item
    return items[0][1]


def resolve_feeds(
    discovery: dict[str, Any], language: str | None = None
) -> dict[str, str]:
    """Resolve gbfs.json discovery payload to a feed-name-to-URL mapping."""
    data = discovery.get("data")
    if not isinstance(data, dict):
        raise InvalidFeed("gbfs.json does not contain the 'data' key")

    if isinstance(data.get("feeds"), list):
        feeds_list = data["feeds"]
    else:
        feeds_list = _pick_language(
            (
                (lang, value["feeds"])
                for lang, value in data.items()
                if isinstance(value, dict) and isinstance(value.get("feeds"), list)
            ),
            language,
        )
        if feeds_list is None:
            raise InvalidFeed("gbfs.json does not contain any feed list")

    # Entries with a non-string name or URL are unusable: a URL that isn't text
    # would otherwise reach the HTTP client and raise a raw TypeError.
    feeds = {
        feed["name"]: feed["url"]
        for feed in feeds_list
        if isinstance(feed, dict)
        and isinstance(feed.get("name"), str)
        and isinstance(feed.get("url"), str)
    }
    for required in (FEED_STATION_INFORMATION, FEED_STATION_STATUS):
        if required not in feeds:
            raise InvalidFeed(f"The GBFS feed does not publish {required}")
    return feeds


def localized_text(value: Any, language: str | None) -> str | None:
    """Extract localized string from a plain text value or GBFS 3.0 translation list."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return _pick_language(
            (
                (item.get("language"), item["text"])
                for item in value
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            ),
            language,
        )
    return None


def parse_timestamp(value: Any) -> datetime | None:
    """Parse POSIX epoch seconds or an RFC 3339 string into an aware UTC datetime.

    Accepts a finite number (not a bool) within the datetime range, so a
    millisecond epoch is rejected rather than misread, and a string with an
    explicit offset. Anything else, including an impossible date, gives None.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return dt_util.utc_from_timestamp(value)
        except ValueError, OverflowError, OSError:
            return None
    if isinstance(value, str):
        try:
            parsed = dt_util.parse_datetime(value)
            # Require timezone offset to prevent ambiguous local timestamps
            return parsed.astimezone(UTC) if parsed and parsed.tzinfo else None
        except ValueError, OverflowError:
            # parse_datetime raises on impossible dates such as February 30; an
            # offset can also push the instant outside the datetime range
            return None
    return None


def _count(value: Any) -> int | None:
    """Return value as an int if it's a whole number from 0 to 2**53, else None.

    Accepts an int (not a bool) or a float with no fraction, since some feed
    serializers write counts as `5.0`. NaN, infinity, `5.5` and values above
    the bound give None, so a sum of counts stays within float range.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    if isinstance(value, (int, float)) and 0 <= value <= MAX_COUNT:
        return int(value)
    return None


def _first_count(record: dict[str, Any], *fields: str) -> int | None:
    """Return the first valid count among the fields, skipping invalid values."""
    return next(
        (count for field in fields if (count := _count(record.get(field))) is not None),
        None,
    )


def _as_bool(value: Any) -> bool | None:
    """Return a bool as is and the GBFS 1.x integers 1 and 0 as True and False.

    Anything else, such as the text "false" or the number 2, gives None.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def _vehicle_type_key(value: Any) -> str | None:
    """Return a vehicle_type_id as text if it's a string or an int (not a bool)."""
    if isinstance(value, str):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def ebike_type_ids(vehicle_types: dict[str, Any]) -> set[str]:
    """Extract vehicle type IDs representing electric bicycles.

    Skips entries whose ID isn't a string or an int, or whose form_factor or
    propulsion_type isn't a string.
    """
    data = vehicle_types.get("data")
    types = data.get("vehicle_types") if isinstance(data, dict) else None
    if not isinstance(types, list):
        return set()
    ids: set[str] = set()
    for vehicle_type in types:
        if not isinstance(vehicle_type, dict):
            continue
        type_id = _vehicle_type_key(vehicle_type.get("vehicle_type_id"))
        form_factor = vehicle_type.get("form_factor")
        propulsion = vehicle_type.get("propulsion_type")
        if (
            type_id is not None
            and isinstance(form_factor, str)
            and isinstance(propulsion, str)
            and form_factor in EBIKE_FORM_FACTORS
            and propulsion in EBIKE_PROPULSION_TYPES
        ):
            ids.add(type_id)
    return ids


def _ebikes_available(record: dict[str, Any], ebike_types: set[str]) -> int | None:
    """Extract available e-bikes from a valid direct count or the type breakdown."""
    if (direct := _count(record.get("num_ebikes_available"))) is not None:
        return direct
    counts = record.get("vehicle_types_available")
    if not ebike_types or not isinstance(counts, list):
        return None
    return sum(
        count
        for item in counts
        if isinstance(item, dict)
        and _vehicle_type_key(item.get("vehicle_type_id")) in ebike_types
        and (count := _count(item.get("count"))) is not None
    )


@dataclass(frozen=True, kw_only=True, slots=True)
class StationStatus:
    """Normalized status for a bike-share station across GBFS versions."""

    bikes_available: int | None = None
    ebikes_available: int | None = None
    bikes_disabled: int | None = None
    docks_available: int | None = None
    docks_disabled: int | None = None
    is_renting: bool | None = None
    is_returning: bool | None = None
    last_reported: datetime | None = None

    @classmethod
    def from_feed(cls, record: dict[str, Any], ebike_types: set[str]) -> StationStatus:
        """Parse a raw station_status.json record into StationStatus."""
        return cls(
            bikes_available=_first_count(
                record, "num_bikes_available", "num_vehicles_available"
            ),
            ebikes_available=_ebikes_available(record, ebike_types),
            bikes_disabled=_first_count(
                record, "num_bikes_disabled", "num_vehicles_disabled"
            ),
            docks_available=_count(record.get("num_docks_available")),
            docks_disabled=_count(record.get("num_docks_disabled")),
            is_renting=_as_bool(record.get("is_renting")),
            is_returning=_as_bool(record.get("is_returning")),
            last_reported=parse_timestamp(record.get("last_reported")),
        )


class GbfsCoordinator(DataUpdateCoordinator[dict[str, StationStatus]]):
    """Coordinator that polls station_status.json for all stations."""

    config_entry: GbfsConfigEntry

    def __init__(self, hass: HomeAssistant, entry: GbfsConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self._session = async_get_clientsession(hass)
        self._url: str = entry.data[CONF_URL]
        self._feeds: dict[str, str] = {}
        self.station_info: dict[str, dict[str, Any]] = {}
        self.ebike_types: set[str] = set()
        self.raw_status: dict[str, dict[str, Any]] = {}
        self.published_fields: set[str] = set()

    def station_name(self, station_id: str) -> str | None:
        """Return station name in Home Assistant's language if available."""
        info = self.station_info.get(station_id, {})
        return localized_text(info.get("name"), self.hass.config.language)

    def station_location(self, station_id: str) -> tuple[float, float] | None:
        """Return (lat, lon) if both are real numbers within range, else None.

        The range comparison also rejects NaN and infinity. Bools and strings
        are not coordinates.
        """
        info = self.station_info.get(station_id, {})
        lat, lon = info.get("lat"), info.get("lon")
        if any(
            isinstance(value, bool) or not isinstance(value, (int, float))
            for value in (lat, lon)
        ):
            return None
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            return float(lat), float(lon)
        return None

    async def _async_setup(self) -> None:
        """Perform initial feed discovery and load station metadata."""
        try:
            self._feeds, stations = await async_fetch_stations(
                self._session, self._url, self.hass.config.language
            )
        except GbfsError as err:
            raise UpdateFailed(str(err)) from err
        self.station_info = {
            str(station["station_id"]): station for station in stations
        }
        self.ebike_types = await self._async_ebike_types()

    async def _async_ebike_types(self) -> set[str]:
        """Fetch and identify e-bike vehicle types if published."""
        if (url := self._feeds.get(FEED_VEHICLE_TYPES)) is None:
            return set()
        try:
            return ebike_type_ids(await async_fetch_json(self._session, url))
        except GbfsError as err:
            _LOGGER.warning("Not counting e-bikes by vehicle type: %s", err)
            return set()

    async def _async_update_data(self) -> dict[str, StationStatus]:
        """Fetch and parse station_status.json for all stations."""
        try:
            status = await async_fetch_json(
                self._session, self._feeds[FEED_STATION_STATUS]
            )
            stations = status["data"]["stations"]
            if not isinstance(stations, list):
                raise TypeError("'stations' is not a list")
        except GbfsError as err:
            raise UpdateFailed(str(err)) from err
        except (KeyError, TypeError) as err:
            raise UpdateFailed(f"Malformed station_status.json: {err}") from err

        self.raw_status = {
            str(station["station_id"]): station
            for station in stations
            if isinstance(station, dict) and "station_id" in station
        }
        self.published_fields = {
            field for station in self.raw_status.values() for field in station
        }

        # Respect a valid feed ttl, kept between the default and a ceiling so a
        # bad value can't stall updates
        if (ttl := _count(status.get("ttl"))) is not None:
            seconds = min(MAX_SCAN_INTERVAL, max(DEFAULT_SCAN_INTERVAL, ttl))
            interval = timedelta(seconds=seconds)
            if self.update_interval != interval:
                _LOGGER.debug("Adjusting poll interval to %s due to feed ttl", interval)
                self.update_interval = interval

        return {
            station_id: StationStatus.from_feed(record, self.ebike_types)
            for station_id, record in self.raw_status.items()
        }
