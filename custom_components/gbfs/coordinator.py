"""DataUpdateCoordinator for GBFS bike-share feeds."""

from __future__ import annotations

import codecs
from collections.abc import Iterable
import contextlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import ipaddress
import json
import logging
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from yarl import URL

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_STATIONS,
    CONF_URL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    FEED_STATION_INFORMATION,
    FEED_STATION_STATUS,
    FEED_VEHICLE_TYPES,
    MAX_FEED_BYTES,
    MAX_FEED_MIB,
    MAX_SCAN_INTERVAL,
    USED_FEEDS,
    CannotConnect,
    GbfsError,
    InvalidFeed,
)

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)
READ_CHUNK_BYTES = 64 * 1024

# Vehicle types (GBFS 2.1+) categorized as e-bikes
EBIKE_FORM_FACTORS = frozenset({"bicycle", "cargo_bicycle"})
EBIKE_PROPULSION_TYPES = frozenset({"electric_assist", "electric"})

# The largest integer a float holds exactly, so sums of counts stay finite
MAX_COUNT = 2**53

# Feeds an operator publishes are untrusted: a feed must not be able to make the
# integration fetch the user's own network. Names under these suffixes resolve
# only on a local network or are reserved for one.
INTERNAL_SUFFIXES = (
    ".localhost",
    ".localdomain",
    ".local",
    ".internal",
    ".lan",
    ".home",
    ".home.arpa",
)
INVALID_URL = "<invalid URL>"
MASK = "***"
# IPv6 prefixes that carry an IPv4 address in their last 32 bits: NAT64, the
# deprecated IPv4-compatible form and SIIT
EMBEDDED_IPV4_NETWORKS = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("::/96"),
    ipaddress.IPv6Network("::ffff:0:0:0/96"),
)

type GbfsConfigEntry = ConfigEntry[GbfsCoordinator]


def sanitize_url(url: str) -> str:
    """Return the URL without credentials, for logs, errors and diagnostics.

    Drops the userinfo and the fragment and masks every query value, keeping the
    keys and the `&` or `;` that separates them. A bare query token has no key,
    so it is masked whole. The path is kept. Never raises: input that can't be
    parsed, that has an "@" after the host, or that holds control characters a
    feed could use to forge log lines, gives a placeholder.
    """
    try:
        parts = urlsplit(url)
        # An unencoded "/", "?" or "#" in a password ends the netloc early, so part
        # of the password reads as a host, path or query, and the "@" that ended
        # the userinfo lands after the cut. No parser sees a password there, so
        # refuse any "@" after the host. A legitimate one is refused too: it costs
        # only the readable URL in a log.
        if "@" in f"{parts.path}{parts.query}{parts.fragment}":
            return INVALID_URL
        # Defense in depth: keep a malformed port (not a number, out of range) out
        # of the logs
        _ = parts.port
        # Pairs split on "&" and ";", each kept as it was; empty pairs are dropped
        pieces = re.split("([&;])", parts.query)
        pairs: list[str] = []
        for sep, pair in zip(["", *pieces[1::2]], pieces[::2], strict=True):
            if pair:
                key, equals, _value = pair.partition("=")
                pairs.append(
                    (sep if pairs else "") + (key + "=" + MASK if equals else MASK)
                )
        result = urlunsplit(
            parts._replace(
                netloc=parts.netloc.rpartition("@")[2],
                query="".join(pairs),
                fragment="",
            )
        )
    except Exception:
        return INVALID_URL
    return result if result.isprintable() else INVALID_URL


def published_fields(raw_status: dict[str, dict[str, Any]]) -> set[str]:
    """Return the field names any station publishes in a poll, for diagnostics."""
    return {field for station in raw_status.values() for field in station}


def _is_global(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if the address is public, including any IPv4 address it embeds.

    ipaddress already treats 6to4, Teredo and IPv4-mapped literals as non-global
    when they embed a private address. It calls NAT64, IPv4-compatible and SIIT
    addresses global whatever they embed, and multicast and site-local ones
    global too, so those are handled here. The embedded IPv4 address gets every
    check, multicast included. A zoned IPv6 literal (`...%eth0`) is never global:
    a zone names a local interface, but ipaddress ignores it and calls
    `64:ff9b::808:808%eth0` global.
    """
    if not address.is_global or address.is_multicast:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        if address.scope_id is not None or address.is_site_local:
            return False
        if any(address in network for network in EMBEDDED_IPV4_NETWORKS):
            return _is_global(ipaddress.IPv4Address(address.packed[-4:]))
    return True


def _is_internal_host(host: str) -> bool:
    """Return True if the host is, or can resolve to, a non-public address.

    Takes the host as yarl reports it, which is what aiohttp connects to. It
    flags IP literals that aren't globally routable, forms a resolver can read as
    IPv4 (`127.1`, `2130706433`, `0x7f.0.0.1`), and names that are local by
    convention: `localhost`, a single label such as `supervisor`, and the
    suffixes in INTERNAL_SUFFIXES. It can't see what a public name resolves to.
    """
    host = host.lower().removesuffix(".")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return not _is_global(address)
    labels = host.split(".")
    # An empty label (`a..b`) isn't a valid name: fail closed
    if "" in labels or len(labels) == 1:
        return True
    last = labels[-1]
    return (
        last.isdigit()
        or last.startswith("0x")
        or host == "localhost"
        or host.endswith(INTERNAL_SUFFIXES)
    )


def feed_host(url: str) -> str | None:
    """Return the host of an absolute http(s) URL, or None if it isn't usable.

    Uses the parser aiohttp uses, so a URL accepted here is one it can request,
    and the host is the one it connects to.
    """
    try:
        parsed = URL(url)
        host = parsed.host
    except Exception:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.absolute or not host:
        return None
    return host


def _error_reason(err: Exception) -> str:
    """Describe a failed request without echoing the request URL.

    aiohttp puts the URL, with any credentials, in the text of most of its errors.
    Only a status and reason, and a connection failure's host and port, are safe
    to show. Even a timeout isn't: aiohttp's ConnectionTimeoutError names the URL.
    """
    if isinstance(err, aiohttp.ClientResponseError):
        return f"{err.status} {err.message}".strip()
    if isinstance(err, aiohttp.ClientConnectorError):
        return str(err)
    return type(err).__name__


# Declared charsets that are honored. Any other (punycode, idna, unicode_escape
# and similar decoders are quadratic) falls back to UTF-8: a feed could otherwise
# stall the event loop with one header. These are the names codecs.lookup returns.
TEXT_CODECS = frozenset(
    {
        "utf-8",
        "utf-8-sig",
        "utf-16",
        "utf-16-le",
        "utf-16-be",
        "utf-32",
        "utf-32-le",
        "utf-32-be",
        "ascii",
        *(f"iso8859-{n}" for n in (*range(1, 12), *range(13, 17))),
        *(f"cp{n}" for n in range(1250, 1259)),
        "koi8-r",
        "koi8-u",
        "shift_jis",
        "cp932",
        "euc_jp",
        "iso2022_jp",
        "gb2312",
        "gbk",
        "gb18030",
        "big5",
        "euc_kr",
        "cp949",
        "cp874",
        "tis-620",
        "big5hkscs",
        "cp866",
        "shift_jis_2004",
        "euc_jis_2004",
    }
)


def _decode_body(body: bytes | bytearray, charset: str | None) -> str:
    """Decode a feed body to text in the declared charset, or in UTF-8.

    The charset counts only if it is in TEXT_CODECS. A BOM stays in the text.
    The bytes aren't stripped first, since a stray byte would break a UTF-16 or
    UTF-32 code unit, and the copy would add a third buffer to the peak.
    """
    encoding = "utf-8"
    if charset:
        with contextlib.suppress(LookupError, ValueError, TypeError):
            name = codecs.lookup(charset).name
            if name in TEXT_CODECS:
                encoding = name
    return body.decode(encoding)


def _parse_text(text: str) -> Any:
    """Parse JSON text; empty or blank text gives None.

    json.loads skips JSON whitespace (space, tab, LF, CR) at both ends itself, so
    the text isn't stripped, which would copy up to 32 MiB. Other whitespace, such
    as a form feed, is invalid JSON.

    Deliberately the stdlib parser, not Home Assistant's orjson default: it
    accepts what feeds publish (NaN, Infinity, integers beyond 64 bits), where
    orjson would turn the feed into InvalidFeed, and it needs less memory and
    time than orjson on adversarial data. Raises ValueError, or RecursionError
    for data nested too deep.
    """
    return None if not text or text.isspace() else json.loads(text)


def _too_large(url: str) -> InvalidFeed:
    return InvalidFeed(f"{sanitize_url(url)} is larger than {MAX_FEED_MIB} MiB")


def _declared_length(resp: aiohttp.ClientResponse) -> int | None:
    """The Content-Length header as a number, or None if missing or unparsable."""
    try:
        return int(resp.headers.get("Content-Length", ""))
    except ValueError:
        return None


async def async_fetch_json(session: aiohttp.ClientSession, url: str) -> dict[str, Any]:
    """Download and parse JSON from a feed URL.

    Reads at most MAX_FEED_BYTES. The body is parsed whatever its content type,
    because some feeds return JSON as text/plain.
    """
    try:
        async with session.get(url, timeout=REQUEST_TIMEOUT) as resp:
            resp.raise_for_status()
            # The size on the wire, so only an early reject: the body can be
            # compressed, and the header can be missing or wrong
            if (declared := _declared_length(resp)) and declared > MAX_FEED_BYTES:
                raise _too_large(url)
            # aiohttp decompresses before this stream, so it bounds a gzip bomb too
            body = bytearray()
            async for chunk in resp.content.iter_chunked(READ_CHUNK_BYTES):
                body += chunk
                if len(body) > MAX_FEED_BYTES:
                    raise _too_large(url)
            charset = resp.charset
        text = _decode_body(body, charset)
        # Free each buffer before the next step builds its own copy of the data
        del body
        data = _parse_text(text)
        del text
    # The errors chained to these ones carry the raw URL, so they aren't chained
    except (aiohttp.ClientError, TimeoutError) as err:
        raise CannotConnect(
            f"Error querying {sanitize_url(url)}: {_error_reason(err)}"
        ) from None
    except ValueError, RecursionError:
        raise InvalidFeed(f"Invalid JSON in {sanitize_url(url)}") from None
    if not isinstance(data, dict):
        raise InvalidFeed(f"Unexpected response in {sanitize_url(url)}")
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
    feeds = resolve_feeds(discovery, language, url)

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
    discovery: dict[str, Any], language: str | None, discovery_url: str
) -> dict[str, str]:
    """Resolve gbfs.json discovery payload to a feed-name-to-URL mapping.

    Returns only the feeds the integration requests (USED_FEEDS) that have a
    usable URL: absolute, http or https, with a host. A required feed without
    one raises InvalidFeed, and an optional one is skipped. When the discovery
    URL is public, a feed on an internal host is rejected or skipped the same
    way, so a public feed can't point the integration at the user's network. A
    discovery file on an internal host, such as a feed served on the LAN, may
    list internal feeds.
    """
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

    # Only the feeds the integration requests are kept: their names are constants,
    # so no text from the feed reaches a message or a log, however long the list.
    # Entries with a non-string URL are unusable: it would otherwise reach the
    # HTTP client and raise a raw TypeError.
    feeds = {
        feed["name"]: feed["url"]
        for feed in feeds_list
        if isinstance(feed, dict)
        and feed.get("name") in USED_FEEDS
        and isinstance(feed.get("url"), str)
    }
    for required in (FEED_STATION_INFORMATION, FEED_STATION_STATUS):
        if required not in feeds:
            raise InvalidFeed(f"The GBFS feed does not publish {required}")

    # An unusable discovery host is treated as public: fail closed
    discovery_host = feed_host(discovery_url)
    guard = discovery_host is None or not _is_internal_host(discovery_host)
    usable: dict[str, str] = {}
    for name, url in feeds.items():
        is_required = name in (FEED_STATION_INFORMATION, FEED_STATION_STATUS)
        shown = sanitize_url(url)
        if (host := feed_host(url)) is None:
            if is_required:
                raise InvalidFeed(f"The URL of {name} is not usable: {shown}")
            _LOGGER.debug("Skipping feed %s: unusable URL %s", name, shown)
        elif guard and _is_internal_host(host):
            if is_required:
                raise InvalidFeed(
                    f"The URL of {name} is on an internal address: {shown}"
                )
            _LOGGER.warning(
                "Skipping feed %s: its URL %s is on an internal address", name, shown
            )
        else:
            usable[name] = url
    return usable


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
    """Extract available e-bikes from a valid direct count or the type breakdown.

    The breakdown sums the entries of the e-bike types. One invalid count, or a
    total above MAX_COUNT, gives None, since a partial sum would undercount. A
    breakdown with no e-bike entry gives 0.
    """
    if (direct := _count(record.get("num_ebikes_available"))) is not None:
        return direct
    counts = record.get("vehicle_types_available")
    if not ebike_types or not isinstance(counts, list):
        return None
    total = 0
    for item in counts:
        if (
            isinstance(item, dict)
            and _vehicle_type_key(item.get("vehicle_type_id")) in ebike_types
        ):
            if (count := _count(item.get("count"))) is None:
                return None
            total += count
    return _count(total)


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


def _update_failed(err: Exception, key: str | None = None) -> UpdateFailed:
    """Build the translated UpdateFailed for a feed error.

    The key defaults to the one of err's GbfsError type. The `error` placeholder
    holds err's message, which names the feed by its sanitized URL.
    """
    if key is None:
        key = "cannot_connect" if isinstance(err, CannotConnect) else "invalid_feed"
    return UpdateFailed(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders={"error": str(err)},
    )


class GbfsCoordinator(DataUpdateCoordinator[dict[str, StationStatus]]):
    """Coordinator that polls station_status.json once per system.

    `raw_status` holds every station the feed publishes, for diagnostics. `data`
    holds only the selected stations, so a change at another station doesn't wake
    the selected stations' entities.
    """

    config_entry: GbfsConfigEntry

    def __init__(self, hass: HomeAssistant, entry: GbfsConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
            # Notify listeners only when the selected stations changed.
            # StationStatus compares by value, so an unchanged poll leaves data equal.
            always_update=False,
        )
        self._session = async_get_clientsession(hass)
        self._url: str = entry.data[CONF_URL]
        self._feeds: dict[str, str] = {}
        self.station_info: dict[str, dict[str, Any]] = {}
        self.ebike_types: set[str] = set()
        self.raw_status: dict[str, dict[str, Any]] = {}

    def feed_statuses(self) -> dict[str, StationStatus]:
        """Parse every station of the last poll, selected or not.

        Costly on large feeds: for setup-time checks of what the feed reports,
        not for each poll.
        """
        return {
            station_id: StationStatus.from_feed(record, self.ebike_types)
            for station_id, record in self.raw_status.items()
        }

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
        # Spelled out per value: any() over both doesn't narrow their types
        if (
            isinstance(lat, bool)
            or not isinstance(lat, (int, float))
            or isinstance(lon, bool)
            or not isinstance(lon, (int, float))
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
            raise _update_failed(err) from err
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
        """Fetch station_status.json and parse the selected stations."""
        try:
            status = await async_fetch_json(
                self._session, self._feeds[FEED_STATION_STATUS]
            )
            stations = status["data"]["stations"]
            if not isinstance(stations, list):
                raise TypeError("'stations' is not a list")
        except GbfsError as err:
            raise _update_failed(err) from err
        except (KeyError, TypeError) as err:
            raise _update_failed(err, "malformed_status") from err

        self.raw_status = {
            str(station["station_id"]): station
            for station in stations
            if isinstance(station, dict) and "station_id" in station
        }

        # Respect a valid feed ttl, kept between the default and MAX_SCAN_INTERVAL
        if (ttl := _count(status.get("ttl"))) is not None:
            seconds = min(MAX_SCAN_INTERVAL, max(DEFAULT_SCAN_INTERVAL, ttl))
            interval = timedelta(seconds=seconds)
            if self.update_interval != interval:
                _LOGGER.debug("Adjusting poll interval to %s due to feed ttl", interval)
                self.update_interval = interval

        # A big system lists thousands of stations, so parse only the selected
        # ones. A selected station the feed omits stays out: its entities are
        # unavailable.
        return {
            station_id: StationStatus.from_feed(record, self.ebike_types)
            for station_id in self.config_entry.options.get(CONF_STATIONS, [])
            if (record := self.raw_status.get(station_id)) is not None
        }
