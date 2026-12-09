"""Tests of feed discovery against real gbfs.json documents."""

from __future__ import annotations

import json
from typing import Any

import pytest

from custom_components.gbfs.const import USED_FEEDS
from custom_components.gbfs.coordinator import resolve_feeds

from .conftest import FIXTURES_DIR

# The gbfs.json of systems that cover the platforms and quirks seen in the
# MobilityData catalog, as each system published it: see the fixture for the list.
SYSTEMS: list[dict[str, Any]] = json.loads(
    (FIXTURES_DIR / "real_discovery.json").read_text()
)


def _language_blocks(gbfs: dict[str, Any]) -> dict[str | None, list[Any]]:
    """Map each language of a discovery document to its feed list (3.0: None)."""
    data = gbfs["data"]
    if isinstance(data.get("feeds"), list):
        return {None: data["feeds"]}
    return {lang: value["feeds"] for lang, value in data.items()}


CASES = [
    pytest.param(system, language, feeds, id=f"{system['name']}-{language}")
    for system in SYSTEMS
    for language, feeds in _language_blocks(system["gbfs"]).items()
]


@pytest.mark.parametrize(("system", "language", "feeds"), CASES)
def test_real_feeds_resolve_untouched(
    system: dict[str, Any], language: str | None, feeds: list[dict[str, Any]]
) -> None:
    """URL validation and the guard drop none of the feeds the integration requests."""
    resolved = resolve_feeds(system["gbfs"], language, system["discovery_url"])

    expected = {
        feed["name"]: feed["url"]
        for feed in feeds
        if feed.get("name") in USED_FEEDS and isinstance(feed.get("url"), str)
    }
    assert resolved == expected
    assert {"station_information", "station_status"} <= resolved.keys()


def test_real_feeds_cover_the_systems() -> None:
    """The fixture holds the 24 systems the test is meant to cover."""
    assert len(SYSTEMS) == 24
    assert len({system["discovery_url"] for system in SYSTEMS}) == 24


def test_relay_lists_http_feeds_in_https_file() -> None:
    """Relay publishes http:// feeds in an https:// file, and they stay allowed."""
    relay = next(system for system in SYSTEMS if system["name"] == "Relay Bike Share")
    assert relay["discovery_url"].startswith("https://")

    resolved = resolve_feeds(relay["gbfs"], "en", relay["discovery_url"])

    assert resolved["station_status"].startswith("http://")
    assert resolved["station_information"].startswith("http://")
