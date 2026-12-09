"""Tests that a failed update reports a translated error."""

from __future__ import annotations

import logging

import pytest

from custom_components.gbfs.const import DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import translation
from homeassistant.helpers.update_coordinator import UpdateFailed

from .conftest import (
    FEED_BASE_V3,
    ORIGIN,
    FeedError,
    FeedOverride,
    FeedText,
    mock_v2_feeds,
    mock_v3_feeds,
)

INFORMATION_URL = f"{ORIGIN}/gbfs/en/station_information.json"
STATUS_URL = f"{ORIGIN}/gbfs/en/station_status.json"

# What fails, the exception's translation key and the English message
CONNECT_FAILED = pytest.param(
    {"station_status": FeedError(500)},
    "cannot_connect",
    f"Failed to connect to the feed: Error querying {STATUS_URL}: 500",
    id="status_http_500",
)
INVALID_JSON = pytest.param(
    {"station_status": FeedText("{not json", "application/json")},
    "invalid_feed",
    f"The feed is not valid GBFS: Invalid JSON in {STATUS_URL}",
    id="status_invalid_json",
)
NO_STATIONS = pytest.param(
    {"station_status": {"data": {}}},
    "malformed_status",
    "Malformed station_status.json: 'stations'",
    id="status_no_stations",
)
STATIONS_NOT_LIST = pytest.param(
    {"station_status": {"data": {"stations": "x"}}},
    "malformed_status",
    "Malformed station_status.json: 'stations' is not a list",
    id="status_stations_not_list",
)
POLL_FAILURES = [CONNECT_FAILED, INVALID_JSON, NO_STATIONS, STATIONS_NOT_LIST]
# station_information is read once, in the coordinator's setup
SETUP_FAILURES = [
    *POLL_FAILURES,
    pytest.param(
        {"station_information": FeedError(500)},
        "cannot_connect",
        f"Failed to connect to the feed: Error querying {INFORMATION_URL}: 500",
        id="information_http_500",
    ),
    pytest.param(
        {"station_information": FeedText("{not json", "application/json")},
        "invalid_feed",
        f"The feed is not valid GBFS: Invalid JSON in {INFORMATION_URL}",
        id="information_invalid_json",
    ),
]


@pytest.mark.parametrize(("overrides", "key", "message"), SETUP_FAILURES)
async def test_setup_retry_reason_is_translated(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry,
    caplog: pytest.LogCaptureFixture,
    overrides: dict[str, FeedOverride],
    key: str,
    message: str,
) -> None:
    """The retry reason is the English text, with the feed named by its URL."""
    caplog.set_level(logging.INFO)
    mock_v2_feeds(aioclient_mock, overrides=overrides)

    assert not await hass.config_entries.async_setup(config_entry.entry_id)

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert config_entry.reason == message
    assert config_entry.error_reason_translation_key == key
    assert config_entry.error_reason_translation_placeholders == {
        "error": message.partition(": ")[2]
    }
    assert f"not ready yet: {message}" in caplog.text


@pytest.mark.parametrize(("overrides", "key", "message"), POLL_FAILURES)
async def test_poll_failure_log_is_translated(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry,
    caplog: pytest.LogCaptureFixture,
    overrides: dict[str, FeedOverride],
    key: str,
    message: str,
) -> None:
    """The coordinator logs the English text, and keeps the key and placeholder."""
    mock_v2_feeds(aioclient_mock)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data

    aioclient_mock.clear_requests()
    mock_v2_feeds(aioclient_mock, overrides=overrides)
    await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    assert f"Error fetching gbfs data: {message}" in caplog.text
    error = coordinator.last_exception
    assert isinstance(error, UpdateFailed)
    assert str(error) == message
    assert error.translation_domain == DOMAIN
    assert error.translation_key == key
    assert error.translation_placeholders == {"error": message.partition(": ")[2]}


async def test_message_stays_english_in_another_language(
    hass: HomeAssistant, aioclient_mock, config_entry_v3
) -> None:
    """Home Assistant renders an exception message in English, whatever the language."""
    hass.config.language = "es"
    mock_v3_feeds(aioclient_mock, overrides={"station_status": FeedError(500)})

    assert not await hass.config_entries.async_setup(config_entry_v3.entry_id)

    assert config_entry_v3.reason == (
        "Failed to connect to the feed: Error querying "
        f"{FEED_BASE_V3}/station_status.json: 500"
    )


@pytest.mark.parametrize("language", ["es", "es-419"])
async def test_spanish_exception_messages(hass: HomeAssistant, language: str) -> None:
    """Each exception message loads in Spanish and carries the error detail.

    Home Assistant falls back to English for a key a language lacks, so a message
    equal to the English one means the Spanish key is missing.
    """
    english = await translation.async_get_translations(
        hass, "en", "exceptions", {DOMAIN}
    )
    spanish = await translation.async_get_translations(
        hass, language, "exceptions", {DOMAIN}
    )

    prefix = f"component.{DOMAIN}.exceptions."
    keys = [key for key in english if key.startswith(prefix)]
    assert keys
    for key in keys:
        assert spanish[key] != english[key], key
        assert "{error}" in spanish[key], key
