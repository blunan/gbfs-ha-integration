"""Tests for GBFS config flow and options flow."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import aiohttp
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.gbfs.config_flow import GbfsConfigFlow
from custom_components.gbfs.const import (
    CONF_STATIONS,
    CONF_URL,
    DOMAIN,
    EXAMPLE_URL,
    FEED_SYSTEM_INFORMATION,
)
from custom_components.gbfs.coordinator import async_fetch_json, async_fetch_stations
from homeassistant import config_entries
from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from .conftest import (
    DISCOVERY_PATH,
    FEED_BASE_V3,
    FEED_PATH,
    GBFS_URL,
    GBFS_URL_V3,
    ORIGIN,
    FeedError,
    FeedOverride,
    FeedText,
    finish_user_flow,
    load_json_fixture,
    mock_v2_feeds,
    mock_v3_feeds,
)

# A host whose discovery document is unreachable
BROKEN_ORIGIN = "https://broken.example.com"

PASSWORD = "pa55word"
SECRET = "t0psecret"

# Entries that hold GBFS_URL's feed, as another flow would leave them: one with the
# normalized unique ID, and one made before the userinfo left the ID
LEGACY_URL = f"https://user:{PASSWORD}@gbfs.example.com/gbfs/gbfs.json"
HOLDERS = pytest.mark.parametrize(
    "holder",
    [
        pytest.param({"data": {CONF_URL: GBFS_URL}, "unique_id": GBFS_URL}, id="plain"),
        pytest.param(
            {"data": {CONF_URL: LEGACY_URL}, "unique_id": LEGACY_URL},
            id="legacy_userinfo",
        ),
        # Only the unique ID matches; the stored URL is another feed's
        pytest.param(
            {
                "data": {CONF_URL: "https://other.example.com/gbfs.json"},
                "unique_id": GBFS_URL,
            },
            id="unique_id_only",
        ),
    ],
)


def _station_labels(result: dict[str, Any]) -> list[str]:
    """Return station picker labels from form schema in display order."""
    selector = result["data_schema"].schema[CONF_STATIONS]
    return [option["label"] for option in selector.config["options"]]


async def test_full_flow(hass: HomeAssistant, mock_feeds) -> None:
    """Happy path: URL → station selection → entry created."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["description_placeholders"] == {"example_url": EXAMPLE_URL}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: GBFS_URL}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "stations"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: ["1", "3"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Example Bikes"
    assert result["data"] == {CONF_URL: GBFS_URL}
    assert result["options"] == {CONF_STATIONS: ["1", "3"]}
    assert result["result"].unique_id == GBFS_URL


@pytest.mark.parametrize(
    ("language", "title", "labels"),
    [
        ("en", "Example Bikes", ["Estación Gamma", "Station Alpha", "Station Beta"]),
        (
            "es",
            "Bicis de Ejemplo",
            ["Estación Alfa", "Estación Beta", "Estación Gamma"],
        ),
    ],
)
async def test_full_flow_v3(
    hass: HomeAssistant,
    mock_feeds_v3,
    language: str,
    title: str,
    labels: list[str],
) -> None:
    """GBFS 3.0: system and station names in Home Assistant's language."""
    hass.config.language = language
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: GBFS_URL_V3}
    )
    assert result["step_id"] == "stations"
    assert _station_labels(result) == labels

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: ["1"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == title


async def test_cannot_connect(hass: HomeAssistant, aioclient_mock) -> None:
    """Network error in gbfs.json shows cannot_connect."""
    aioclient_mock.get(GBFS_URL, exc=aiohttp.ClientError("boom"))

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: GBFS_URL}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}

    await finish_user_flow(hass, aioclient_mock, result)


async def test_invalid_feed(hass: HomeAssistant, aioclient_mock) -> None:
    """Non-GBFS JSON payload shows invalid_feed."""
    aioclient_mock.get(GBFS_URL, json={"hello": "world"})

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: GBFS_URL}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_feed"}

    await finish_user_flow(hass, aioclient_mock, result)


@pytest.mark.parametrize(
    "url",
    [GBFS_URL, "HTTPS://GBFS.EXAMPLE.COM/gbfs/gbfs.json/"],
    ids=["same", "case_and_trailing_slash"],
)
async def test_already_configured(
    hass: HomeAssistant, aioclient_mock, config_entry, url: str
) -> None:
    """The same feed, or a variant of its URL, cannot be configured twice."""
    # Both URLs are served, so a fetch before the abort would be counted
    mock_v2_feeds(aioclient_mock)
    aioclient_mock.get(f"{GBFS_URL}/", json=load_json_fixture("gbfs.json"))

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: url}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    # Aborts on the unique ID, before fetching anything
    assert aioclient_mock.call_count == 0


async def test_retry_after_error(hass: HomeAssistant, aioclient_mock) -> None:
    """After an error, the form accepts another URL and creates the entry."""
    broken_url = f"{BROKEN_ORIGIN}{DISCOVERY_PATH}"
    mock_v2_feeds(
        aioclient_mock,
        base_url=BROKEN_ORIGIN,
        overrides={"gbfs": FeedError(exc=aiohttp.ClientError("boom"))},
    )
    mock_v2_feeds(aioclient_mock)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: broken_url}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "cannot_connect"}

    # The host's casing differs from the mock; the unique ID is normalized
    url = "https://GBFS.EXAMPLE.COM/gbfs/gbfs.json"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: url}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "stations"
    assert not result.get("errors")

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: ["1"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_URL: url}
    # From the successful submission, not the failed one
    assert result["result"].unique_id == GBFS_URL


async def test_options_flow_v3(
    hass: HomeAssistant, mock_feeds_v3, config_entry_v3
) -> None:
    """GBFS 3.0: the options flow lists translated station names."""
    assert await hass.config_entries.async_setup(config_entry_v3.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(config_entry_v3.entry_id)
    assert _station_labels(result) == [
        "Estación Gamma",
        "Station Alpha",
        "Station Beta",
    ]


async def test_feed_without_usable_stations(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """A feed with no usable station shows invalid_feed: there is nothing to pick.

    The payloads that raise InvalidFeed are tested on async_fetch_stations;
    test_invalid_feed shows the flow maps it.
    """
    mock_v2_feeds(
        aioclient_mock,
        overrides={"station_information": {"data": {"stations": []}}},
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: GBFS_URL}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "invalid_feed"}

    await finish_user_flow(hass, aioclient_mock, result)


@pytest.mark.parametrize("url", [7, ["x"], {"a": 1}], ids=["int", "list", "dict"])
async def test_non_string_system_information_url(
    hass: HomeAssistant, aioclient_mock, url: Any
) -> None:
    """An unusable system_information URL is ignored: the title is the hostname."""
    discovery = load_json_fixture("gbfs_v3.json")
    for feed in discovery["data"]["feeds"]:
        if feed["name"] == "system_information":
            feed["url"] = url
    mock_v3_feeds(aioclient_mock, overrides={"gbfs": discovery})

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: GBFS_URL_V3}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "stations"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: ["1"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "gbfs.example.com"


async def test_stations_step_rejects_empty_selection(
    hass: HomeAssistant, mock_feeds
) -> None:
    """Submitting no stations re-shows the picker with an error."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: GBFS_URL}
    )
    labels = _station_labels(result)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: []}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "stations"
    assert result["errors"] == {CONF_STATIONS: "no_stations"}
    assert _station_labels(result) == labels

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: ["2"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"] == {CONF_STATIONS: ["2"]}


async def _set_up_state(
    hass: HomeAssistant,
    aioclient_mock,
    entry,
    state: ConfigEntryState,
    overrides: dict[str, FeedOverride] | None = None,
) -> None:
    """Put the entry in the given state, then serve the feeds with overrides."""
    if state is ConfigEntryState.SETUP_RETRY:
        mock_v2_feeds(aioclient_mock, overrides={"station_status": FeedError(500)})
        assert not await hass.config_entries.async_setup(entry.entry_id)
        aioclient_mock.clear_requests()
    mock_v2_feeds(aioclient_mock, overrides=overrides)
    assert entry.state is state


NOT_LOADED_STATES = pytest.mark.parametrize(
    "state",
    [ConfigEntryState.NOT_LOADED, ConfigEntryState.SETUP_RETRY],
    ids=["not_loaded", "setup_retry"],
)


@NOT_LOADED_STATES
async def test_options_flow_entry_not_loaded(
    hass: HomeAssistant, aioclient_mock, config_entry, state: ConfigEntryState
) -> None:
    """The flow lists the feed's stations, preselecting the current options."""
    await _set_up_state(hass, aioclient_mock, config_entry, state)
    before = aioclient_mock.call_count

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert _station_labels(result) == ["Station Alpha", "Station Beta", "Station Gamma"]
    assert result["data_schema"]({}) == {CONF_STATIONS: ["1", "2"]}
    # One fetch per flow: gbfs.json and station_information.json, nothing else
    assert [str(call[1]) for call in aioclient_mock.mock_calls[before:]] == [
        GBFS_URL,
        f"{ORIGIN}{FEED_PATH}/station_information.json",
    ]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_STATIONS: ["3"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options == {CONF_STATIONS: ["3"]}

    # The changed selection reloads the entry, so a retrying entry loads with it
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert set(config_entry.runtime_data.data) == {"3"}


# A retrying entry is the one whose selection may need fixing. The flow doesn't read
# the state, and test_options_flow_entry_not_loaded runs it in each.
async def test_options_flow_cannot_connect(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """An unreachable feed aborts the flow."""
    await _set_up_state(
        hass,
        aioclient_mock,
        config_entry,
        ConfigEntryState.SETUP_RETRY,
        {"gbfs": FeedError(exc=aiohttp.ClientError("boom"))},
    )

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"station_information": {}}, id="malformed"),
        pytest.param(
            {"station_information": {"data": {"stations": []}}}, id="no_stations"
        ),
    ],
)
async def test_options_flow_invalid_feed(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry,
    overrides: dict[str, FeedOverride],
) -> None:
    """A malformed payload, or one with no usable stations, aborts the flow.

    The two come from different branches of the flow; which payloads are malformed
    is tested on async_fetch_stations.
    """
    await _set_up_state(
        hass, aioclient_mock, config_entry, ConfigEntryState.SETUP_RETRY, overrides
    )

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "invalid_feed"


async def test_integer_station_ids_are_offered_and_stored_as_text(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """A feed that writes station IDs as numbers still gives text IDs."""
    information = load_json_fixture("station_information.json")
    stations = information["data"]["stations"]
    for station in stations:
        station["station_id"] = int(station["station_id"])
    # No name: the label is the ID
    stations.append({"station_id": 4})
    mock_v2_feeds(aioclient_mock, overrides={"station_information": information})

    result = await _start_user_flow(hass)

    selector = result["data_schema"].schema[CONF_STATIONS]
    assert selector.config["options"] == [
        {"value": "4", "label": "4"},
        {"value": "1", "label": "Station Alpha"},
        {"value": "2", "label": "Station Beta"},
        {"value": "3", "label": "Station Gamma"},
    ]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: ["1", "4"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"] == {CONF_STATIONS: ["1", "4"]}


async def test_options_flow_lists_new_stations(
    hass: HomeAssistant, aioclient_mock, mock_feeds, config_entry
) -> None:
    """A station added to the feed after setup is offered without a reload."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    information = load_json_fixture("station_information.json")
    information["data"]["stations"].append({"station_id": "4", "name": "Station Delta"})
    aioclient_mock.clear_requests()
    mock_v2_feeds(aioclient_mock, overrides={"station_information": information})

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert _station_labels(result) == [
        "Station Alpha",
        "Station Beta",
        "Station Delta",
        "Station Gamma",
    ]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_STATIONS: ["1", "4"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options == {CONF_STATIONS: ["1", "4"]}


@NOT_LOADED_STATES
async def test_options_flow_drops_retired_station(
    hass: HomeAssistant, aioclient_mock, config_entry, state: ConfigEntryState
) -> None:
    """A selected station the feed no longer publishes isn't offered or kept."""
    information = load_json_fixture("station_information.json")
    information["data"]["stations"] = [
        station
        for station in information["data"]["stations"]
        if station["station_id"] != "2"
    ]
    await _set_up_state(
        hass,
        aioclient_mock,
        config_entry,
        state,
        {"station_information": information},
    )

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert _station_labels(result) == ["Station Alpha", "Station Gamma"]
    assert result["data_schema"]({}) == {CONF_STATIONS: ["1"]}

    # Submitting the preselection saves it without the retired station
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options == {CONF_STATIONS: ["1"]}


async def test_options_flow_rejects_empty_selection(
    hass: HomeAssistant, aioclient_mock, mock_feeds, config_entry
) -> None:
    """Submitting no stations re-shows the picker, without fetching again."""
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    labels = _station_labels(result)
    calls = aioclient_mock.call_count

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_STATIONS: []}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert result["errors"] == {CONF_STATIONS: "no_stations"}
    assert _station_labels(result) == labels
    assert result["data_schema"]({}) == {CONF_STATIONS: ["1", "2"]}
    assert config_entry.options == {CONF_STATIONS: ["1", "2"]}
    assert aioclient_mock.call_count == calls

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_STATIONS: ["3"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options == {CONF_STATIONS: ["3"]}

    # The saved selection reloads the entry, which fetches the feed again
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert set(config_entry.runtime_data.data) == {"3"}
    assert aioclient_mock.call_count > calls


# --- another entry takes the feed while a flow is under way ---


async def _start_user_flow(hass: HomeAssistant, url: str = GBFS_URL):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: url}
    )


@HOLDERS
async def test_stations_step_aborts_if_another_entry_took_the_feed(
    hass: HomeAssistant, mock_feeds, holder: dict[str, Any]
) -> None:
    """An entry added while the station form is open isn't replaced or duplicated.

    Home Assistant doesn't refuse an entry with an ID that is taken: it removes the
    entry that has it. And it can't see a legacy ID, so it would add a second one.
    """
    result = await _start_user_flow(hass)
    assert result["step_id"] == "stations"
    other = MockConfigEntry(domain=DOMAIN, title="Other", **holder)
    other.add_to_hass(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: ["1"]}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert hass.config_entries.async_entries(DOMAIN) == [other]


@HOLDERS
async def test_user_flow_aborts_if_another_entry_took_the_feed_while_fetching(
    hass: HomeAssistant, mock_feeds, holder: dict[str, Any]
) -> None:
    """An entry added during the feed fetch ends the flow before the station form."""

    async def fetch_then_add(*args: Any, **kwargs: Any):
        result = await async_fetch_stations(*args, **kwargs)
        MockConfigEntry(domain=DOMAIN, **holder).add_to_hass(hass)
        return result

    with patch(
        "custom_components.gbfs.config_flow.async_fetch_stations",
        side_effect=fetch_then_add,
    ):
        result = await _start_user_flow(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_user_flow_aborts_if_another_entry_took_the_feed_during_the_name_fetch(
    hass: HomeAssistant, mock_feeds
) -> None:
    """The system name is a second fetch, so the check follows it too."""

    async def fetch_then_add(*args: Any, **kwargs: Any):
        result = await async_fetch_json(*args, **kwargs)
        MockConfigEntry(
            domain=DOMAIN, data={CONF_URL: GBFS_URL}, unique_id=GBFS_URL
        ).add_to_hass(hass)
        return result

    with patch(
        "custom_components.gbfs.config_flow.async_fetch_json",
        side_effect=fetch_then_add,
    ):
        result = await _start_user_flow(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_stations_step_aborts_if_a_reconfigure_moved_an_entry_onto_the_feed(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """A reconfigure isn't stopped by a flow that is open for the same feed."""
    new_origin = "https://new.example.com"
    other = MockConfigEntry(
        domain=DOMAIN,
        title="Other",
        data={CONF_URL: f"{new_origin}/gbfs/gbfs.json"},
        options={CONF_STATIONS: ["1", "2"]},
        unique_id=f"{new_origin}/gbfs/gbfs.json",
    )
    other.add_to_hass(hass)
    mock_v2_feeds(aioclient_mock)
    mock_v2_feeds(aioclient_mock, base_url=new_origin)

    result = await _start_user_flow(hass)
    assert result["step_id"] == "stations"
    reconfigure = await other.start_reconfigure_flow(hass)
    reconfigure = await hass.config_entries.flow.async_configure(
        reconfigure["flow_id"], {CONF_URL: GBFS_URL}
    )
    assert reconfigure["reason"] == "reconfigure_successful"
    assert other.unique_id == GBFS_URL

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: ["1"]}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert hass.config_entries.async_entries(DOMAIN) == [other]
    assert other.data == {CONF_URL: GBFS_URL}


async def test_stations_step_ignored_entry_is_replaced(
    hass: HomeAssistant, mock_feeds
) -> None:
    """An ignored entry for the feed doesn't stop the user from adding it."""
    MockConfigEntry(
        domain=DOMAIN, data={}, unique_id=GBFS_URL, source=SOURCE_IGNORE
    ).add_to_hass(hass)

    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: ["1"]}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    entries = hass.config_entries.async_entries(DOMAIN)
    assert [entry.source for entry in entries] == [config_entries.SOURCE_USER]


# --- the entry title ---

HOST = "gbfs.example.com"
SYSTEM_INFORMATION_URL = f"{ORIGIN}{FEED_PATH}/system_information.json"
SYSTEM_INFORMATION_URL_V3 = f"{FEED_BASE_V3}/system_information.json"


async def _title(hass: HomeAssistant, url: str) -> str:
    result = await _start_user_flow(hass, url)
    assert result["step_id"] == "stations"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: ["1"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    return result["title"]


@pytest.mark.parametrize(
    ("override", "title"),
    [
        pytest.param({"data": {"name": "Citi Bike"}}, "Citi Bike", id="system_name"),
        pytest.param(FeedError(500), HOST, id="host_fallback"),
    ],
)
async def test_title(
    hass: HomeAssistant, aioclient_mock, override: FeedOverride, title: str
) -> None:
    """The entry is titled with the system name, or with the host if it is unusable.

    The cases of what makes a name unusable are in test_system_name.
    """
    mock_v2_feeds(aioclient_mock, overrides={"system_information": override})

    assert await _title(hass, GBFS_URL) == title


@pytest.fixture
def system_name(monkeypatch: pytest.MonkeyPatch, fetch_session: aiohttp.ClientSession):
    """Call the flow's _async_system_name for a url and feed list, without a hass."""
    monkeypatch.setattr(
        "custom_components.gbfs.config_flow.async_get_clientsession",
        lambda hass: fetch_session,
    )

    async def call(feeds: dict[str, str] | None = None, url: str = GBFS_URL) -> str:
        flow = GbfsConfigFlow()
        flow.hass = SimpleNamespace(config=SimpleNamespace(language="en"))
        flow._url = url
        flow._feeds = feeds or {}
        return await flow._async_system_name()

    return call


@pytest.mark.parametrize(
    ("override", "title"),
    [
        # One failure of each kind _async_system_name catches
        pytest.param(FeedError(500), HOST, id="cannot_connect"),
        pytest.param(FeedText("not json"), HOST, id="invalid_feed"),
        pytest.param({"data": []}, HOST, id="data_list"),
        pytest.param({"data": None}, HOST, id="data_null"),
        pytest.param({}, HOST, id="no_data"),
        pytest.param({"data": {}}, HOST, id="no_name"),
        pytest.param({"data": {"name": 7}}, HOST, id="name_number"),
        pytest.param({"data": {"name": ""}}, HOST, id="blank"),
        pytest.param({"data": {"name": "   "}}, HOST, id="whitespace"),
        pytest.param({"data": {"name": " \t\n "}}, HOST, id="whitespace_chars"),
        pytest.param({"data": {"name": "Citi Bike"}}, "Citi Bike", id="plain"),
        pytest.param({"data": {"name": "  Citi Bike  "}}, "Citi Bike", id="padded"),
    ],
)
async def test_system_name(
    aioclient_mock, system_name, override: FeedOverride, title: str
) -> None:
    """A system name that is missing, unusable or blank leaves the host as title.

    A failed fetch is one case for each error it raises: which requests and bodies
    fail is tested on async_fetch_json.
    """
    mock_v2_feeds(aioclient_mock, overrides={"system_information": override})

    feeds = {FEED_SYSTEM_INFORMATION: SYSTEM_INFORMATION_URL}
    assert await system_name(feeds) == title


@pytest.mark.parametrize(
    ("name", "title"),
    [
        pytest.param([], HOST, id="empty_list"),
        pytest.param("   ", HOST, id="whitespace_string"),
        pytest.param([{"text": "", "language": "en"}], HOST, id="blank"),
        pytest.param([{"text": "   ", "language": "en"}], HOST, id="whitespace"),
        pytest.param([{"text": 7, "language": "en"}], HOST, id="text_number"),
        pytest.param(
            [{"text": "  Citi Bike  ", "language": "en"}], "Citi Bike", id="padded"
        ),
    ],
)
async def test_system_name_v3(
    aioclient_mock, system_name, name: Any, title: str
) -> None:
    """GBFS 3.0 names, a list of translations, follow the same rules."""
    information = load_json_fixture("system_information_v3.json")
    information["data"]["name"] = name
    mock_v3_feeds(aioclient_mock, overrides={"system_information": information})

    feeds = {FEED_SYSTEM_INFORMATION: SYSTEM_INFORMATION_URL_V3}
    assert await system_name(feeds, GBFS_URL_V3) == title


async def test_system_name_without_the_feed_is_the_host(system_name) -> None:
    """A feed that doesn't publish system_information has no name to fetch."""
    assert await system_name({}) == HOST


async def test_title_host_comes_from_the_parser_aiohttp_uses(system_name) -> None:
    """The fallback names the host aiohttp would connect to, or GBFS if none."""
    # urlparse reads this authority as evil.example; yarl, as aiohttp does, rejects it
    assert (
        await system_name(url="https://gbfs.example.com\\@evil.example/gbfs.json")
        == "GBFS"
    )

    assert await system_name(url="https://Gbfs.Example.com:8443/gbfs.json") == HOST


# --- the options flow, on an unexpected error ---


async def test_options_flow_unexpected_error(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An unexpected error aborts with `unknown` and logs the URL without secrets."""
    url = f"https://user:{PASSWORD}@gbfs.example.com/gbfs.json?key={SECRET}"
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_URL: url},
        options={CONF_STATIONS: ["1"]},
        unique_id="https://gbfs.example.com/gbfs.json?key=" + SECRET,
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.gbfs.config_flow.async_fetch_stations",
        side_effect=RuntimeError("boom"),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "unknown"
    record = next(r for r in caplog.records if "Unexpected error" in r.message)
    assert record.levelno == logging.ERROR
    assert record.exc_info[0] is RuntimeError
    assert "https://gbfs.example.com/gbfs.json?key=***" in caplog.text
    assert PASSWORD not in caplog.text
    assert SECRET not in caplog.text
    assert entry.options == {CONF_STATIONS: ["1"]}
