"""Check the integration's feed URL validation against a catalog of real systems.

Fetches the gbfs.json of every system in the MobilityData catalog and runs the
integration's own resolve_feeds on it, as the config flow would. A system it
rejects, or an optional feed it drops, is a false positive of the URL checks or
of the internal-address guard, or a feed that really is unusable.

With --sizes, it also downloads station_information and station_status of every
station-based system, and checks each body against the feed size cap and the
integration's JSON parsing. It compares the stdlib parser with orjson, which
Home Assistant's json_loads uses. That is about two more requests per system.

Needs the dev environment (scripts/setup): it imports the integration. Run it
rarely, it requests one file from every operator in the catalog.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import csv
from dataclasses import dataclass, field
import io
import json
from pathlib import Path
import re
import sys
import time
from typing import Any

import aiohttp
from yarl import URL

from custom_components.gbfs.config_flow import _unique_id
from custom_components.gbfs.const import (
    FEED_STATION_INFORMATION,
    FEED_STATION_STATUS,
    MAX_FEED_BYTES,
    MAX_FEED_MIB,
    USED_FEEDS,
    InvalidFeed,
)
from custom_components.gbfs.coordinator import (
    _decode_body,
    _parse_text,
    resolve_feeds,
    sanitize_url,
)
from homeassistant.util.json import json_loads

DEFAULT_CATALOG = (
    "https://raw.githubusercontent.com/MobilityData/gbfs/master/systems.csv"
)
USER_AGENT = "gbfs-ha-integration feed audit"
TIMEOUT = aiohttp.ClientTimeout(total=30)
# Both limits count requests in flight: the timeout starts once a request has its
# slot, so waiting for a busy host doesn't count against it. A redirect to another
# host isn't counted there and can still queue in the connector's pool.
CONNECTIONS = 32
CONNECTIONS_PER_HOST = 4
# gbfs.json files are a few kilobytes: anything larger isn't one
MAX_BYTES = 4 * 1024 * 1024
# The feeds measured by --sizes get a cap one chunk above the integration's, so a body
# a little over it is measured instead of cut. Anything larger is reported as over
# the cap without being read in full: 32 requests at a time are in memory.
SIZES_MAX_BYTES = MAX_FEED_BYTES + 64 * 1024
# On HTTP 429, the host gets one request at a time and none for Retry-After (at
# most MAX_WAIT seconds), and the request that was refused is tried again
MAX_ATTEMPTS = 4
DEFAULT_WAIT = 5
MAX_WAIT = 30
REQUIRED = (FEED_STATION_INFORMATION, FEED_STATION_STATUS)


class TooLarge(ValueError):
    """The response is over the byte limit of the request."""


@dataclass
class Body:
    """What --sizes found for one feed body."""

    feed: str
    url: str
    size: int
    # Over SIZES_MAX_BYTES: only the start was read, so the size is a lower bound
    cut: bool = False
    parse_error: str | None = None
    # HTTP 200 with nothing but whitespace: an operator fault, like an HTTP error
    empty: bool = False
    # How stdlib and orjson differ, when one parses the body and the other doesn't
    disagreement: str | None = None
    stdlib_seconds: float = 0.0
    orjson_seconds: float = 0.0


@dataclass
class Result:
    """What the audit found for one system."""

    system: str
    url: str
    error: str | None = None
    station_based: bool = False
    rejected: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    bodies: list[Body] = field(default_factory=list)
    not_fetched: list[str] = field(default_factory=list)


def esc(text: Any) -> str:
    """Show text from a catalog or a feed with control characters escaped."""
    return repr(str(text))[1:-1]


def _retry_after_seconds(header: str) -> int:
    """Seconds to leave a host alone after HTTP 429, from its Retry-After header.

    Only 1 to 4 ASCII digits count. str.isdigit() also accepts digits such as a
    superscript two, which int() rejects, and numbers over 4,300 digits, which int()
    rejects too. A date or anything else gets DEFAULT_WAIT. The result is 1 to MAX_WAIT.
    """
    wait = int(header) if re.fullmatch(r"[0-9]{1,4}", header) else DEFAULT_WAIT
    return min(max(wait, 1), MAX_WAIT)


class Host:
    """Request pacing for one host."""

    def __init__(self) -> None:
        self.slots = asyncio.Semaphore(CONNECTIONS_PER_HOST)
        # After an HTTP 429 the host gets one request at a time
        self.serial = asyncio.Lock()
        self.limited = False
        self.resume_at = 0.0


class Fetcher:
    """Fetches URLs with a global and a per-host limit on requests in flight."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self.session = session
        self.total = asyncio.Semaphore(CONNECTIONS)
        self.hosts: collections.defaultdict[str, Host] = collections.defaultdict(Host)

    async def get(self, url: str) -> bytearray:
        """Return the body of url; raise ValueError with the reason on failure."""
        return (await self.fetch(url))[0]

    async def fetch(
        self, url: str, max_bytes: int = MAX_BYTES
    ) -> tuple[bytearray, str | None]:
        """Return the body of url and its charset; raise ValueError on failure.

        A body over max_bytes raises TooLarge.
        """
        try:
            host = self.hosts[URL(url).host or ""]
        except ValueError:
            raise ValueError("invalid URL") from None
        loop = asyncio.get_running_loop()
        async with host.slots:
            for attempt in range(1, MAX_ATTEMPTS + 1):
                if host.limited:
                    async with host.serial:
                        await asyncio.sleep(max(0, host.resume_at - loop.time()))
                        body = await self._request(url, host, max_bytes)
                else:
                    body = await self._request(url, host, max_bytes)
                if body is not None:
                    return body
                if attempt == MAX_ATTEMPTS:
                    raise ValueError("HTTP 429")
        raise AssertionError("unreachable")

    async def _request(
        self, url: str, host: Host, max_bytes: int
    ) -> tuple[bytearray, str | None] | None:
        """Return the body and charset, or None after an HTTP 429 (which pauses the host)."""
        async with self.total:
            try:
                async with self.session.get(url, timeout=TIMEOUT) as resp:
                    if resp.status == 429:
                        wait = _retry_after_seconds(resp.headers.get("Retry-After", ""))
                        host.limited = True
                        host.resume_at = asyncio.get_running_loop().time() + wait
                        return None
                    if resp.status >= 400:
                        raise ValueError(f"HTTP {resp.status}")
                    body = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        body += chunk
                        if len(body) > max_bytes:
                            raise TooLarge("response too large")
                    # Not copied: a bytes copy of a body near the cap doubles the peak
                    return body, resp.charset
            except (aiohttp.ClientError, TimeoutError) as err:
                # The text of aiohttp errors holds the URL, which can hold a key
                raise ValueError(type(err).__name__) from None


def feed_blocks(discovery: dict[str, Any]) -> dict[str | None, list[Any]]:
    """Map each language of a discovery document to its feeds (GBFS 3.0: None)."""
    data = discovery.get("data")
    if not isinstance(data, dict):
        return {}
    if isinstance(data.get("feeds"), list):
        return {None: data["feeds"]}
    return {
        language: value["feeds"]
        for language, value in data.items()
        if isinstance(value, dict) and isinstance(value.get("feeds"), list)
    }


def named(feeds: list[Any]) -> set[str]:
    """The feeds the integration requests that are listed, whatever their URL."""
    return {
        feed["name"]
        for feed in feeds
        if isinstance(feed, dict) and feed.get("name") in USED_FEEDS
    }


def listed(feeds: list[Any]) -> dict[str, str]:
    """The feeds the integration requests, with a text URL, as resolve_feeds reads them."""
    return {
        feed["name"]: feed["url"]
        for feed in feeds
        if isinstance(feed, dict)
        and feed.get("name") in USED_FEEDS
        and isinstance(feed.get("url"), str)
    }


def _parse_seconds(parse: Any, text: str) -> tuple[Any, str | None, float]:
    """Parse text; return the value, the error type and message, and the time."""
    start = time.perf_counter()
    try:
        value = parse(text)
    except (ValueError, RecursionError) as err:
        return (
            None,
            f"{type(err).__name__}: {str(err)[:80]}",
            time.perf_counter() - start,
        )
    return value, None, time.perf_counter() - start


def check_body(
    feed: str, url: str, body: bytes | bytearray, charset: str | None
) -> Body:
    """Measure a body, parse it as the integration does and compare the parsers.

    Text and parse trees can be 100 MB each for a big body, and many bodies are in
    flight, so they are dropped as soon as they have been compared.
    """
    result = Body(feed, sanitize_url(url), len(body))
    try:
        text = _decode_body(body, charset)
    except ValueError as err:
        result.parse_error = f"invalid JSON ({type(err).__name__})"
        return result
    data, error, result.stdlib_seconds = _parse_seconds(_parse_text, text)
    if error:
        result.parse_error = f"invalid JSON ({error.split(':')[0]})"
    elif data is None:
        result.empty = True
    elif not isinstance(data, dict):
        result.parse_error = "not a JSON object"
    if text and not text.isspace():
        other, orjson_error, result.orjson_seconds = _parse_seconds(json_loads, text)
        if bool(error) != bool(orjson_error):
            result.disagreement = (
                f"stdlib: {esc(error or 'parses')}, "
                f"orjson: {esc(orjson_error or 'parses')}"
            )
        elif not error and data != other:
            # orjson reads an integer beyond 64 bits as a float. Both parsers
            # succeeded, so there is no NaN here to make equal values differ.
            result.disagreement = "both parse, to different values"
        del other
    del data, text
    return result


async def audit_bodies(
    fetcher: Fetcher, result: Result, feeds: list[tuple[str, str]]
) -> None:
    """Fetch the required feeds of a system and record how each body fares."""

    async def one(feed: str, url: str) -> None:
        try:
            body, charset = await fetcher.fetch(url, SIZES_MAX_BYTES)
        except TooLarge:
            result.bodies.append(
                Body(
                    feed,
                    sanitize_url(url),
                    SIZES_MAX_BYTES,
                    cut=True,
                )
            )
        except ValueError as err:
            result.not_fetched.append(f"{feed} {sanitize_url(url)} | {esc(err)}")
        else:
            result.bodies.append(check_body(feed, url, body, charset))

    await asyncio.gather(*(one(feed, url) for feed, url in feeds))


def read_discovery(
    body: bytes | bytearray, charset: str | None
) -> tuple[dict[str, Any], None] | tuple[None, str]:
    """Read gbfs.json as async_fetch_json does; return the document or the error."""
    try:
        text = _decode_body(body, charset)
        data = _parse_text(text)
    except (ValueError, RecursionError) as err:
        if isinstance(err, UnicodeDecodeError):
            return None, "undecodable text"
        return None, "invalid JSON"
    if data is None:
        return None, "empty body"
    if not isinstance(data, dict):
        return None, "not a JSON object"
    return data, None


def lenient_read(body: bytes | bytearray) -> dict[str, Any] | None:
    """The JSON object in body read as json.loads reads bytes, or None.

    Only used after read_discovery failed, so the extra parse of a body of up to
    MAX_BYTES happens on the failure path alone.
    """
    try:
        data = json.loads(body)
    except ValueError, RecursionError:
        return None
    return data if isinstance(data, dict) else None


async def audit_system(
    fetcher: Fetcher, system: str, url: str, sizes: bool = False
) -> Result:
    result = Result(system, sanitize_url(url))
    to_measure: dict[str, str] = {}  # URL -> feed name
    # What the config flow checks before it fetches anything
    if _unique_id(url) is None:
        result.rejected.append("the config flow shows invalid_url")
    try:
        body, charset = await fetcher.fetch(url)
    except ValueError as err:
        result.error = str(err)
        return result
    discovery, error = read_discovery(body, charset)
    if discovery is None:
        # A lenient read (json.loads on the bytes detects a BOM and UTF-16/32) that
        # succeeds where the integration's fails is a file no user can set up from.
        # Anything else (HTML, empty, garbage) isn't a gbfs.json at all.
        discovery = lenient_read(body)
        if discovery is None:
            result.error = error
            return result
        result.rejected.append(f"the integration can't read gbfs.json: {error}")

    for language, feeds in feed_blocks(discovery).items():
        published = listed(feeds)
        names = named(feeds)
        if not all(name in names for name in REQUIRED):
            continue
        result.station_based = True
        label = esc(language or "3.0")
        try:
            resolved = resolve_feeds(discovery, language, url)
        except InvalidFeed as err:
            result.rejected.append(f"{label}: {esc(err)}")
            continue
        result.dropped.extend(
            f"{label}: {name} {sanitize_url(feed_url)}"
            for name, feed_url in published.items()
            if name not in resolved
        )
        # Languages often list the same files: each URL is fetched once
        for name in REQUIRED:
            if name in resolved:
                to_measure.setdefault(resolved[name], name)
    if sizes:
        await audit_bodies(
            fetcher, result, [(name, feed_url) for feed_url, name in to_measure.items()]
        )
    return result


def read_catalog(rows: str) -> list[tuple[str, str]]:
    """Return (system, discovery URL) for every catalog row that has a URL."""
    reader = csv.DictReader(io.StringIO(rows))
    column = next(c for c in reader.fieldnames or [] if "Auto-Discovery" in c)
    # A short row has no value for the column: DictReader gives None
    return [
        (f"{row.get('System ID', '')} ({row.get('Name', '')})", url)
        for row in reader
        if (url := (row.get(column) or "").strip())
    ]


def report_sizes(results: list[Result]) -> bool:
    """Print the --sizes findings; return True if any body is a failure."""
    bodies = [(r, b) for r in results for b in r.bodies]
    over = [(r, b) for r, b in bodies if b.size > MAX_FEED_BYTES]
    unparsed = [(r, b) for r, b in bodies if b.parse_error]
    empty = [(r, b) for r, b in bodies if b.empty]
    disagree = [(r, b) for r, b in bodies if b.disagreement]
    not_fetched = [(r, line) for r in results for line in r.not_fetched]
    mb = 1_000_000
    print(
        f"\nSizes: {len(bodies)} bodies from {sum(bool(r.bodies) for r in results)} systems"
    )
    print(f"Limit: {MAX_FEED_MIB} MiB ({MAX_FEED_BYTES / mb:.2f} MB)")
    print("Largest:")
    for r, b in sorted(bodies, key=lambda rb: rb[1].size, reverse=True)[:10]:
        shown = f"over {b.size / mb:.2f} MB" if b.cut else f"{b.size / mb:.2f} MB"
        print(
            f"  {shown:>16}  {b.size / MAX_FEED_BYTES:6.1%}  {esc(r.system)} | {b.feed}"
        )
    print(f"Over the limit: {len(over)}")
    print(f"Not parsed by the integration's helper: {len(unparsed)}")
    print(f"Empty body (not counted as a failure): {len(empty)}")
    # Informational: the integration parses with stdlib alone
    print(f"stdlib and orjson disagree (not counted as a failure): {len(disagree)}")
    for name in ("stdlib", "orjson"):
        times = [getattr(b, f"{name}_seconds") for _, b in bodies]
        print(
            f"Parse time, {name}: total {sum(times):.2f} s, longest {max(times, default=0):.3f} s"
        )
    print(f"Bodies not fetched (not counted as a failure): {len(not_fetched)}")
    reasons = collections.Counter(line.rsplit(" | ", 1)[-1] for _, line in not_fetched)
    for reason, count in reasons.most_common():
        print(f"  {count:4d}  {reason}")
    for title, found, detail in (
        ("Over the limit", over, lambda b: f"{b.size} bytes"),
        ("Not parsed by the helper", unparsed, lambda b: b.parse_error),
        ("Empty body (not counted as a failure)", empty, lambda b: "empty body"),
        (
            "stdlib and orjson disagree (not counted as a failure)",
            disagree,
            lambda b: b.disagreement,
        ),
    ):
        if found:
            print(f"\n{title}:")
            for r, b in found:
                print(f"  {esc(r.system)} | {b.url} | {detail(b)}")
    return bool(over or unparsed)


async def run(catalog: str, sizes: bool = False) -> int:
    connector = aiohttp.TCPConnector(limit=0, limit_per_host=CONNECTIONS_PER_HOST)
    async with aiohttp.ClientSession(
        connector=connector, headers={"User-Agent": USER_AGENT}
    ) as session:
        fetcher = Fetcher(session)
        if catalog.startswith(("http://", "https://")):
            rows = (await fetcher.get(catalog)).decode("utf-8-sig")
        else:
            rows = Path(catalog).read_text(encoding="utf-8-sig")
        systems = read_catalog(rows)
        results = await asyncio.gather(
            *(audit_system(fetcher, system, url, sizes) for system, url in systems)
        )

    unreachable = [r for r in results if r.error]
    rejected = [r for r in results if r.rejected]
    dropped = [r for r in results if r.dropped]
    reasons = collections.Counter(r.error for r in unreachable)
    print(f"Catalog: {sanitize_url(catalog)}")
    print(f"Systems: {len(results)}")
    print(f"Fetched: {len(results) - len(unreachable)}")
    print(f"Not fetched: {len(unreachable)}")
    for reason, count in reasons.most_common():
        print(f"  {count:4d}  {reason}")
    print(f"Station-based: {sum(r.station_based for r in results)}")
    print(f"Rejected: {len(rejected)}")
    print(
        f"Optional feeds dropped: {sum(len(r.dropped) for r in dropped)}"
        f" (in {len(dropped)} systems)"
    )

    for title, found, detail in (
        ("Rejected", rejected, lambda r: r.rejected),
        ("Optional feeds dropped", dropped, lambda r: r.dropped),
        ("Not fetched (not counted as a failure)", unreachable, lambda r: [r.error]),
    ):
        if found:
            print(f"\n{title}:")
            for r in found:
                for line in detail(r):
                    print(f"  {esc(r.system)} | {r.url} | {line}")
    failed = bool(rejected or dropped)
    if sizes:
        failed = report_sizes(results) or failed
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--catalog",
        default=DEFAULT_CATALOG,
        help="systems.csv as a path or URL (default: %(default)s)",
    )
    parser.add_argument(
        "--sizes",
        action="store_true",
        help="also download station_information and station_status of every"
        " station-based system and check them against the feed size cap and"
        " the integration's JSON parsing",
    )
    args = parser.parse_args()
    return asyncio.run(run(args.catalog, args.sizes))


if __name__ == "__main__":
    sys.exit(main())
