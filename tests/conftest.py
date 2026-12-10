"""Shared fixtures for GBFS tests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.gbfs.const import CONF_STATIONS, CONF_URL, DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult, FlowResultType

FIXTURES_DIR = Path(__file__).parent / "fixtures"

# The fixture feeds publish absolute URLs on this origin.
ORIGIN = "https://gbfs.example.com"

# Paths of the discovery document and of the feeds it lists
DISCOVERY_PATH = "/gbfs/gbfs.json"
FEED_PATH = "/gbfs/en"
DISCOVERY_PATH_V3 = "/gbfs/3.0/gbfs.json"
FEED_PATH_V3 = "/gbfs/3.0"

GBFS_URL = f"{ORIGIN}{DISCOVERY_PATH}"

GBFS_URL_V3 = f"{ORIGIN}{DISCOVERY_PATH_V3}"
FEED_BASE_V3 = f"{ORIGIN}{FEED_PATH_V3}"

# The feed size cap the tests run with: far below 32 MiB, but above every fixture
SMALL_FEED_CAP = 4096

# "gbfs" is the discovery document; the rest are the feeds it lists.
FEEDS_V2 = ("gbfs", "system_information", "station_information", "station_status")
FEEDS_V3 = (
    "gbfs",
    "system_information",
    "vehicle_types",
    "station_information",
    "station_status",
)


@dataclass(frozen=True)
class FeedError:
    """Make a mocked feed fail: answer with an HTTP status, or raise exc."""

    status: int = 500
    exc: Exception | None = None


@dataclass(frozen=True)
class FeedText:
    """Serve a raw body with the given content type.

    For invalid JSON, or valid JSON with a non-JSON content type.
    """

    text: str
    content_type: str = "text/plain"


# What an override replaces a feed with: its JSON payload, a raw body or a failure.
type FeedOverride = dict[str, Any] | list[Any] | FeedError | FeedText


def _gbfs_feeds(*feeds: dict[str, Any]) -> dict[str, Any]:
    return {"data": {"en": {"feeds": list(feeds)}}}


_STATION_STATUS = {
    "name": "station_status",
    "url": f"{ORIGIN}{FEED_PATH}/station_status.json",
}

# Payloads the feed fetch rejects as InvalidFeed: (overrides, message)
MALFORMED_FEEDS = [
    pytest.param(
        {"station_information": {}},
        "Malformed station_information.json: 'data'",
        id="missing_data",
    ),
    pytest.param(
        {"station_information": {"data": {"stations": None}}},
        "Malformed station_information.json: 'stations' is not a list",
        id="stations_null",
    ),
    pytest.param(
        {"station_information": {"data": {"stations": {"1": {"station_id": "1"}}}}},
        "Malformed station_information.json: 'stations' is not a list",
        id="stations_object",
    ),
    pytest.param(
        {"station_information": FeedText("[]", "application/json")},
        "Unexpected response in",
        id="top_level_list",
    ),
    pytest.param(
        {
            "gbfs": _gbfs_feeds(
                {"name": ["station_information"], "url": "https://x/si.json"},
                _STATION_STATUS,
            )
        },
        "The GBFS feed does not publish station_information",
        id="unhashable_feed_name",
    ),
    pytest.param(
        {
            "gbfs": _gbfs_feeds(
                {"name": "station_information", "url": 7}, _STATION_STATUS
            )
        },
        "The GBFS feed does not publish station_information",
        id="non_string_feed_url",
    ),
]

# Valid for setup, which keeps going with no stations, but unusable for a flow, which
# rejects the empty result of async_fetch_stations
UNUSABLE_STATION_LISTS = [
    pytest.param({"station_information": {"data": {"stations": []}}}, id="empty_list"),
    pytest.param(
        {"station_information": {"data": {"stations": [{"name": "No ID"}, 5]}}},
        id="no_usable_records",
    ),
]


def json_body(size: int) -> str:
    """A JSON object that is exactly size bytes long, in ASCII."""
    frame = '{"pad":""}'
    return f'{{"pad":"{"x" * (size - len(frame))}"}}'


def load_json_fixture(name: str) -> dict[str, Any]:
    """Load a JSON fixture from tests/fixtures."""
    return json.loads((FIXTURES_DIR / name).read_text())


def _mock_feeds(
    aioclient_mock,
    *,
    feeds: tuple[str, ...],
    discovery_path: str,
    feed_path: str,
    fixture_suffix: str,
    base_url: str,
    skip: tuple[str, ...],
    overrides: dict[str, FeedOverride] | None,
) -> None:
    overrides = overrides or {}
    unknown = (set(skip) | set(overrides)) - set(feeds)
    if unknown:
        # A typo would otherwise silently leave the default feed in place.
        raise ValueError(f"Unknown feeds {sorted(unknown)}, expected {feeds}")
    if both := set(skip) & set(overrides):
        raise ValueError(f"Feeds {sorted(both)} are both skipped and overridden")

    for feed in feeds:
        if feed in skip:
            continue
        path = discovery_path if feed == "gbfs" else f"{feed_path}/{feed}.json"
        url = base_url + path
        override = overrides.get(feed)
        if isinstance(override, FeedError):
            aioclient_mock.get(url, status=override.status, exc=override.exc)
        elif isinstance(override, FeedText):
            aioclient_mock.get(
                url,
                text=override.text,
                headers={"Content-Type": override.content_type},
            )
        elif override is not None:
            aioclient_mock.get(url, json=override)
        else:
            # Point the absolute feed URLs of gbfs.json at base_url.
            text = (FIXTURES_DIR / f"{feed}{fixture_suffix}.json").read_text()
            aioclient_mock.get(url, json=json.loads(text.replace(ORIGIN, base_url)))


def mock_v2_feeds(
    aioclient_mock,
    *,
    base_url: str = ORIGIN,
    skip: tuple[str, ...] = (),
    overrides: dict[str, FeedOverride] | None = None,
) -> None:
    """Mock a GBFS 1.x/2.x system with fixture data.

    The system lives at base_url (another host mocks an independent system).
    Feeds named in skip are not registered; feeds named in overrides answer
    with the given payload, FeedText or FeedError instead of the fixture. A
    "gbfs" override is served as given: its feed URLs aren't rewritten for
    base_url.

    The first matching registration answers a request, so to re-mock a feed
    after setup call aioclient_mock.clear_requests() first, which also drops
    the other registrations.
    """
    _mock_feeds(
        aioclient_mock,
        feeds=FEEDS_V2,
        discovery_path=DISCOVERY_PATH,
        feed_path=FEED_PATH,
        fixture_suffix="",
        base_url=base_url,
        skip=skip,
        overrides=overrides,
    )


def mock_v3_feeds(
    aioclient_mock,
    *,
    base_url: str = ORIGIN,
    skip: tuple[str, ...] = (),
    overrides: dict[str, FeedOverride] | None = None,
) -> None:
    """Mock a GBFS 3.0 system with fixture data; see mock_v2_feeds."""
    _mock_feeds(
        aioclient_mock,
        feeds=FEEDS_V3,
        discovery_path=DISCOVERY_PATH_V3,
        feed_path=FEED_PATH_V3,
        fixture_suffix="_v3",
        base_url=base_url,
        skip=skip,
        overrides=overrides,
    )


async def finish_user_flow(
    hass: HomeAssistant, aioclient_mock, result: FlowResult
) -> FlowResult:
    """Show that a user form that reported an error still takes a good feed.

    Serves the fixture feed in place of whatever was mocked, submits GBFS_URL on
    the open form and selects a station.
    """
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    aioclient_mock.clear_requests()
    mock_v2_feeds(aioclient_mock)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: GBFS_URL}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "stations"
    assert not result.get("errors")

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: ["1"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == GBFS_URL
    return result


@pytest.fixture
def small_feed_cap(monkeypatch) -> int:
    """Lower the feed size cap to SMALL_FEED_CAP instead of building 32 MiB bodies."""
    monkeypatch.setattr(
        "custom_components.gbfs.coordinator.MAX_FEED_BYTES", SMALL_FEED_CAP
    )
    return SMALL_FEED_CAP


@pytest.fixture
async def fetch_session(aioclient_mock) -> AsyncGenerator[aiohttp.ClientSession]:
    """A client session served by aioclient_mock, for tests that need no hass."""
    session = aioclient_mock.create_session(asyncio.get_running_loop())
    yield session
    await session.close()


@pytest.fixture
def mock_feeds(aioclient_mock):
    """Mock a GBFS 2.x system, with the four feeds, from fixture data."""
    mock_v2_feeds(aioclient_mock)
    return aioclient_mock


@pytest.fixture
def mock_feeds_v3(aioclient_mock):
    """Mock a GBFS 3.0 system, including vehicle types, from fixture data."""
    mock_v3_feeds(aioclient_mock)
    return aioclient_mock


@pytest.fixture
def config_entry(hass) -> MockConfigEntry:
    """Config entry with stations 1 and 2 selected."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Example Bikes",
        data={CONF_URL: GBFS_URL},
        options={CONF_STATIONS: ["1", "2"]},
        unique_id=GBFS_URL.rstrip("/"),
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def config_entry_v3(hass) -> MockConfigEntry:
    """Config entry for the GBFS 3.0 feed, with stations 1 and 2 selected."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Example Bikes",
        data={CONF_URL: GBFS_URL_V3},
        options={CONF_STATIONS: ["1", "2"]},
        unique_id=GBFS_URL_V3,
    )
    entry.add_to_hass(hass)
    return entry
