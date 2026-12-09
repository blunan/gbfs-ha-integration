"""Check the integration's feed URL validation against a catalog of real systems.

Fetches the gbfs.json of every system in the MobilityData catalog and runs the
integration's own resolve_feeds on it, as the config flow would. A system it
rejects, or an optional feed it drops, is a false positive of the URL checks or
of the internal-address guard, or a feed that really is unusable.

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
import sys
from typing import Any

import aiohttp
from yarl import URL

from custom_components.gbfs.config_flow import _unique_id
from custom_components.gbfs.const import (
    FEED_STATION_INFORMATION,
    FEED_STATION_STATUS,
    USED_FEEDS,
    InvalidFeed,
)
from custom_components.gbfs.coordinator import resolve_feeds, sanitize_url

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
# On HTTP 429, the host gets one request at a time and none for Retry-After (at
# most MAX_WAIT seconds), and the request that was refused is tried again
MAX_ATTEMPTS = 4
DEFAULT_WAIT = 5
MAX_WAIT = 30
REQUIRED = (FEED_STATION_INFORMATION, FEED_STATION_STATUS)


@dataclass
class Result:
    """What the audit found for one system."""

    system: str
    url: str
    error: str | None = None
    station_based: bool = False
    rejected: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)


def esc(text: Any) -> str:
    """Show text from a catalog or a feed with control characters escaped."""
    return repr(str(text))[1:-1]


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

    async def get(self, url: str) -> bytes:
        """Return the body of url; raise ValueError with the reason on failure."""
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
                        body = await self._request(url, host)
                else:
                    body = await self._request(url, host)
                if body is not None:
                    return body
                if attempt == MAX_ATTEMPTS:
                    raise ValueError("HTTP 429")
        raise AssertionError("unreachable")

    async def _request(self, url: str, host: Host) -> bytes | None:
        """Return the body, or None after an HTTP 429 (which pauses the host)."""
        async with self.total:
            try:
                async with self.session.get(url, timeout=TIMEOUT) as resp:
                    if resp.status == 429:
                        retry_after = resp.headers.get("Retry-After", "")
                        wait = (
                            int(retry_after) if retry_after.isdigit() else DEFAULT_WAIT
                        )
                        host.limited = True
                        host.resume_at = asyncio.get_running_loop().time() + min(
                            max(wait, 1), MAX_WAIT
                        )
                        return None
                    if resp.status >= 400:
                        raise ValueError(f"HTTP {resp.status}")
                    body = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        body += chunk
                        if len(body) > MAX_BYTES:
                            raise ValueError("response too large")
                    return bytes(body)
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


def listed(feeds: list[Any]) -> dict[str, str]:
    """The feeds the integration requests, with a text URL, as resolve_feeds reads them."""
    return {
        feed["name"]: feed["url"]
        for feed in feeds
        if isinstance(feed, dict)
        and feed.get("name") in USED_FEEDS
        and isinstance(feed.get("url"), str)
    }


async def audit_system(fetcher: Fetcher, system: str, url: str) -> Result:
    result = Result(system, sanitize_url(url))
    # What the config flow checks before it fetches anything
    if _unique_id(url) is None:
        result.rejected.append("the config flow shows invalid_url")
    try:
        body = await fetcher.get(url)
    except ValueError as err:
        result.error = str(err)
        return result
    try:
        discovery = json.loads(body)
    except ValueError:
        result.error = "invalid JSON"
        return result
    if not isinstance(discovery, dict):
        result.error = "not a JSON object"
        return result

    for language, feeds in feed_blocks(discovery).items():
        published = listed(feeds)
        if not all(name in published for name in REQUIRED):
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
    return result


def read_catalog(rows: str) -> list[tuple[str, str]]:
    """Return (system, discovery URL) for every catalog row that has a URL."""
    reader = csv.DictReader(io.StringIO(rows))
    column = next(c for c in reader.fieldnames or [] if "Auto-Discovery" in c)
    return [
        (f"{row.get('System ID', '')} ({row.get('Name', '')})", row[column].strip())
        for row in reader
        if row[column].strip()
    ]


async def run(catalog: str) -> int:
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
            *(audit_system(fetcher, system, url) for system, url in systems)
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
    return 1 if rejected or dropped else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--catalog",
        default=DEFAULT_CATALOG,
        help="systems.csv as a path or URL (default: %(default)s)",
    )
    return asyncio.run(run(parser.parse_args().catalog))


if __name__ == "__main__":
    sys.exit(main())
