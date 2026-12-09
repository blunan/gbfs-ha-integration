"""Tests of the reconfigure flow, which changes an entry's feed URL."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import patch

import aiohttp
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.gbfs import async_remove_config_entry_device
from custom_components.gbfs.const import CONF_STATIONS, CONF_URL, DOMAIN, EXAMPLE_URL
from custom_components.gbfs.coordinator import async_fetch_stations
from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult, FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component

from .conftest import (
    DISCOVERY_PATH_V3,
    GBFS_URL,
    INVALID_FEEDS,
    ORIGIN,
    FeedError,
    FeedOverride,
    load_json_fixture,
    mock_v2_feeds,
    mock_v3_feeds,
)

# The operator's new home: a GBFS 3.0 system with the same station IDs
NEW_ORIGIN = "https://new.example.com"
NEW_URL = f"{NEW_ORIGIN}{DISCOVERY_PATH_V3}"

PASSWORD = "pa55word"
SECRET = "t0psecret"

NOT_LOADED_STATES = pytest.mark.parametrize(
    "state",
    [ConfigEntryState.NOT_LOADED, ConfigEntryState.SETUP_RETRY],
    ids=["not_loaded", "setup_retry"],
)


async def _start(hass: HomeAssistant, entry: MockConfigEntry) -> FlowResult:
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    return result


async def _submit_url(hass: HomeAssistant, entry: MockConfigEntry, url: str):
    result = await _start(hass, entry)
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: url}
    )


async def _submit_stations(hass: HomeAssistant, result: FlowResult, stations: list):
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: stations}
    )


def _suggested_url(result: FlowResult) -> str:
    key = next(k for k in result["data_schema"].schema if k == CONF_URL)
    return key.description["suggested_value"]


def _registry(
    hass: HomeAssistant, entry: MockConfigEntry
) -> tuple[dict[str, str], dict[str, set[tuple[str, str]]]]:
    """Return the entry's {entity ID: unique ID} and {device ID: identifiers}."""
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return (
        {entity.entity_id: entity.unique_id for entity in entities},
        {device.id: set(device.identifiers) for device in devices},
    )


def _new_feed_status(bikes: int = 4) -> dict[str, Any]:
    """The 3.0 station status, with another bike count at station 1."""
    status = load_json_fixture("station_status_v3.json")
    status["data"]["stations"][0]["num_vehicles_available"] = bikes
    return status


def _new_feed_stations(*station_ids: str) -> dict[str, FeedOverride]:
    """Overrides for a 3.0 feed that publishes only these stations.

    Station 4 exists only here, a copy of station 1.
    """
    information = load_json_fixture("station_information_v3.json")
    status = _new_feed_status()
    delta = {"name": [{"text": "Station Delta", "language": "en"}]}
    for payload, extra in ((information, delta), (status, {})):
        stations = payload["data"]["stations"]
        stations.append({**stations[0], "station_id": "4", **extra})
        payload["data"]["stations"] = [
            station for station in stations if station["station_id"] in station_ids
        ]
    return {"station_information": information, "station_status": status}


async def _set_up(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


# --- the URL step ---


async def test_form_suggests_the_current_url(hass: HomeAssistant, config_entry) -> None:
    """The field starts with the entry's URL as a suggestion, not a default."""
    result = await _start(hass, config_entry)

    assert _suggested_url(result) == GBFS_URL
    # No default: an empty submission is invalid rather than keeping the URL
    with pytest.raises(Exception, match="required key not provided"):
        result["data_schema"]({})
    assert result["description_placeholders"] == {"example_url": EXAMPLE_URL}
    assert not result.get("errors")


async def test_same_url_reloads_and_keeps_everything(
    hass: HomeAssistant, mock_feeds, config_entry
) -> None:
    """Submitting the unchanged URL reloads the entry and changes nothing."""
    hass.config_entries.async_update_entry(config_entry, title="My bikes")
    await _set_up(hass, config_entry)
    coordinator = config_entry.runtime_data
    registry = _registry(hass, config_entry)
    assert registry[0]
    assert registry[1]

    result = await _submit_url(hass, config_entry, GBFS_URL)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data is not coordinator
    assert config_entry.data == {CONF_URL: GBFS_URL}
    assert config_entry.options == {CONF_STATIONS: ["1", "2"]}
    assert config_entry.title == "My bikes"
    assert config_entry.unique_id == GBFS_URL
    assert _registry(hass, config_entry) == registry


async def test_new_url_keeps_stations(
    hass: HomeAssistant, aioclient_mock, mock_feeds, config_entry
) -> None:
    """A GBFS 2.x entry moved to a 3.0 URL keeps its devices and entities."""
    hass.config_entries.async_update_entry(config_entry, title="My bikes")
    await _set_up(hass, config_entry)
    entity_id = "sensor.station_alpha_bikes_available"
    assert hass.states.get(entity_id).state == "9"
    entities, devices = _registry(hass, config_entry)
    mock_v3_feeds(
        aioclient_mock,
        base_url=NEW_ORIGIN,
        overrides={"station_status": _new_feed_status(4)},
    )
    before = aioclient_mock.call_count

    result = await _submit_url(hass, config_entry, f" {NEW_URL} ")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.data == {CONF_URL: NEW_URL}
    assert config_entry.unique_id == NEW_URL
    assert config_entry.options == {CONF_STATIONS: ["1", "2"]}
    # The title stays, and the system name isn't fetched for it
    assert config_entry.title == "My bikes"
    requested = [str(call[1]) for call in aioclient_mock.mock_calls[before:]]
    assert not any("system_information" in url for url in requested)
    # What the entry shows now comes from the new feed
    assert hass.states.get(entity_id).state == "4"
    new_entities, new_devices = _registry(hass, config_entry)
    # The 3.0 feed lists vehicle types, so it may add an e-bikes sensor
    assert entities.items() <= new_entities.items()
    assert new_devices == devices


async def test_prefills_the_typed_url_after_an_error(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """After an error the form keeps what was typed, and a retry succeeds."""
    mock_v3_feeds(
        aioclient_mock,
        base_url=NEW_ORIGIN,
        overrides={"gbfs": FeedError(exc=aiohttp.ClientError("boom"))},
    )
    result = await _submit_url(hass, config_entry, NEW_URL)
    assert result["step_id"] == "reconfigure"
    assert _suggested_url(result) == NEW_URL

    aioclient_mock.clear_requests()
    mock_v3_feeds(aioclient_mock, base_url=NEW_ORIGIN)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: NEW_URL}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert config_entry.data == {CONF_URL: NEW_URL}


@pytest.mark.parametrize(
    "url", ["gbfs.json", "ftp://new.example.com/gbfs.json", "https:///gbfs.json"]
)
async def test_invalid_url(
    hass: HomeAssistant, aioclient_mock, config_entry, url: str
) -> None:
    """A URL that isn't an absolute http(s) URL is rejected before any request."""
    result = await _submit_url(hass, config_entry, url)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "invalid_url"}
    assert aioclient_mock.call_count == 0
    assert config_entry.data == {CONF_URL: GBFS_URL}


async def test_cannot_connect(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """An unreachable new feed shows cannot_connect and changes nothing."""
    mock_v3_feeds(aioclient_mock, base_url=NEW_ORIGIN, overrides={"gbfs": FeedError()})

    result = await _submit_url(hass, config_entry, NEW_URL)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "cannot_connect"}
    assert config_entry.data == {CONF_URL: GBFS_URL}
    assert config_entry.unique_id == GBFS_URL


@pytest.mark.parametrize("overrides", INVALID_FEEDS)
async def test_invalid_feed(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry,
    overrides: dict[str, FeedOverride],
) -> None:
    """A malformed feed, or one with no stations, shows invalid_feed."""
    mock_v2_feeds(aioclient_mock, base_url=NEW_ORIGIN, overrides=overrides)

    result = await _submit_url(hass, config_entry, f"{NEW_ORIGIN}/gbfs/gbfs.json")

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "invalid_feed"}
    assert config_entry.data == {CONF_URL: GBFS_URL}


async def test_not_gbfs(hass: HomeAssistant, aioclient_mock, config_entry) -> None:
    """A document that isn't GBFS shows invalid_feed."""
    aioclient_mock.get(NEW_URL, json={"hello": "world"})

    result = await _submit_url(hass, config_entry, NEW_URL)

    assert result["errors"] == {"base": "invalid_feed"}


async def test_unknown_error_is_logged_without_credentials(
    hass: HomeAssistant, config_entry, caplog: pytest.LogCaptureFixture
) -> None:
    """An unexpected error shows unknown, and the log has no credentials."""
    url = f"https://user:{PASSWORD}@new.example.com/gbfs.json?key={SECRET}"
    with patch(
        "custom_components.gbfs.config_flow.async_fetch_stations",
        side_effect=RuntimeError("boom"),
    ):
        result = await _submit_url(hass, config_entry, url)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}
    record = next(r for r in caplog.records if "Unexpected error" in r.message)
    assert record.levelno == logging.ERROR
    assert record.exc_info[0] is RuntimeError
    assert "https://new.example.com/gbfs.json?key=***" in caplog.text
    assert PASSWORD not in caplog.text
    assert SECRET not in caplog.text
    assert config_entry.data == {CONF_URL: GBFS_URL}


# --- duplicates ---


@pytest.mark.parametrize(
    ("other", "typed"),
    [
        pytest.param(
            {"data": {CONF_URL: NEW_URL}, "unique_id": NEW_URL},
            NEW_URL,
            id="configured",
        ),
        pytest.param(
            {"data": {CONF_URL: NEW_URL}, "unique_id": NEW_URL},
            f"HTTPS://NEW.EXAMPLE.COM{DISCOVERY_PATH_V3}/",
            id="case_and_trailing_slash",
        ),
        pytest.param(
            {"data": {}, "unique_id": NEW_URL, "source": SOURCE_IGNORE},
            NEW_URL,
            id="ignored",
        ),
        pytest.param(
            {
                "data": {
                    CONF_URL: f"https://user:{PASSWORD}@new.example.com/gbfs/3.0/gbfs.json"
                },
                "unique_id": f"https://user:{PASSWORD}@new.example.com/gbfs/3.0/gbfs.json",
            },
            NEW_URL,
            id="legacy_userinfo",
        ),
    ],
)
async def test_another_entry_has_the_feed(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry,
    other: dict[str, Any],
    typed: str,
) -> None:
    """The feed of another entry, ignored or legacy ones included, can't be taken."""
    MockConfigEntry(domain=DOMAIN, **other).add_to_hass(hass)

    result = await _submit_url(hass, config_entry, typed)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    # It aborts before fetching anything, and changes nothing
    assert aioclient_mock.call_count == 0
    assert config_entry.data == {CONF_URL: GBFS_URL}
    assert config_entry.unique_id == GBFS_URL


LEGACY_NEW_URL = f"https://user:{PASSWORD}@new.example.com/gbfs/3.0/gbfs.json"


@pytest.mark.parametrize(
    "other",
    [
        pytest.param({"data": {CONF_URL: NEW_URL}, "unique_id": NEW_URL}, id="plain"),
        pytest.param(
            {"data": {CONF_URL: LEGACY_NEW_URL}, "unique_id": LEGACY_NEW_URL},
            id="legacy_userinfo",
        ),
        pytest.param(
            {"data": {}, "unique_id": NEW_URL, "source": SOURCE_IGNORE},
            id="ignored",
        ),
    ],
)
@pytest.mark.parametrize("stations_lost", [False, True], ids=["all_kept", "lost"])
async def test_another_entry_takes_the_feed_while_fetching(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry,
    other: dict[str, Any],
    stations_lost: bool,
) -> None:
    """An entry added during the fetch stops the reconfigure, with no duplicate ID."""
    overrides = _new_feed_stations("1") if stations_lost else None
    mock_v3_feeds(aioclient_mock, base_url=NEW_ORIGIN, overrides=overrides)
    holder = MockConfigEntry(domain=DOMAIN, **other)

    async def fetch_then_add(*args: Any, **kwargs: Any):
        result = await async_fetch_stations(*args, **kwargs)
        holder.add_to_hass(hass)
        return result

    with patch(
        "custom_components.gbfs.config_flow.async_fetch_stations",
        side_effect=fetch_then_add,
    ):
        result = await _submit_url(hass, config_entry, NEW_URL)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    # The first check passed, so the feed was fetched
    assert aioclient_mock.call_count > 0
    assert config_entry.data == {CONF_URL: GBFS_URL}
    assert config_entry.unique_id == GBFS_URL
    assert config_entry.options == {CONF_STATIONS: ["1", "2"]}
    unique_ids = [e.unique_id for e in hass.config_entries.async_entries(DOMAIN)]
    assert sorted(unique_ids) == sorted([GBFS_URL, holder.unique_id])


async def test_own_legacy_unique_id_becomes_the_normalized_one(
    hass: HomeAssistant, mock_feeds
) -> None:
    """An entry whose ID still has userinfo isn't its own duplicate."""
    legacy = f"https://user:{PASSWORD}@gbfs.example.com/gbfs/gbfs.json"
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Example Bikes",
        data={CONF_URL: legacy},
        options={CONF_STATIONS: ["1", "2"]},
        unique_id=legacy,
    )
    entry.add_to_hass(hass)

    result = await _submit_url(hass, entry, GBFS_URL)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.data == {CONF_URL: GBFS_URL}
    assert entry.unique_id == GBFS_URL
    assert entry.state is ConfigEntryState.LOADED


async def test_another_entry_with_other_feed_is_no_duplicate(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """Entries of other feeds, including an unusable stored URL, don't block."""
    MockConfigEntry(
        domain=DOMAIN,
        data={CONF_URL: "https://other.example.com/gbfs.json"},
        unique_id="https://other.example.com/gbfs.json",
    ).add_to_hass(hass)
    MockConfigEntry(domain=DOMAIN, data={}, unique_id="legacy").add_to_hass(hass)
    MockConfigEntry(domain=DOMAIN, data={CONF_URL: 7}, unique_id="seven").add_to_hass(
        hass
    )
    mock_v3_feeds(aioclient_mock, base_url=NEW_ORIGIN)

    result = await _submit_url(hass, config_entry, NEW_URL)

    assert result["reason"] == "reconfigure_successful"
    assert config_entry.unique_id == NEW_URL


# --- the internal-address guard ---


@pytest.mark.parametrize("host", ["127.0.0.1", "169.254.169.254", "10.0.0.1"])
@pytest.mark.parametrize("feed", ["station_information", "station_status"])
async def test_internal_sub_feed_is_rejected(
    hass: HomeAssistant, aioclient_mock, config_entry, feed: str, host: str
) -> None:
    """A public feed can't point a required feed at an internal host."""
    discovery = load_json_fixture("gbfs_v3.json")
    for item in discovery["data"]["feeds"]:
        if item["name"] == feed:
            item["url"] = f"http://{host}/gbfs/3.0/{feed}.json"
    mock_v3_feeds(aioclient_mock, base_url=NEW_ORIGIN, overrides={"gbfs": discovery})

    result = await _submit_url(hass, config_entry, NEW_URL)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "invalid_feed"}
    # Only the discovery document was requested; the internal host never was
    assert [str(call[1]) for call in aioclient_mock.mock_calls] == [NEW_URL]
    assert config_entry.data == {CONF_URL: GBFS_URL}
    assert config_entry.unique_id == GBFS_URL
    assert config_entry.options == {CONF_STATIONS: ["1", "2"]}


# --- stations the new feed lacks ---


async def test_missing_stations_are_named_and_dropped(
    hass: HomeAssistant,
    aioclient_mock,
    mock_feeds,
    device_registry: dr.DeviceRegistry,
) -> None:
    """The form names the missing stations, as the user sees their devices."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="My bikes",
        data={CONF_URL: GBFS_URL},
        # Station 9 is in no feed, so its device has the fallback name
        options={CONF_STATIONS: ["1", "2", "3", "9"]},
        unique_id=GBFS_URL,
    )
    entry.add_to_hass(hass)
    await _set_up(hass, entry)
    renamed = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_2"), entry.entry_id
    )
    assert renamed is not None
    # A name that would form a link and a heading if shown as typed
    device_registry.async_update_device(
        renamed.id, name_by_user="Beta [click](https://evil.example)\n# Big *x*"
    )
    mock_v3_feeds(
        aioclient_mock,
        base_url=NEW_ORIGIN,
        overrides=_new_feed_stations("1", "4"),
    )

    before = aioclient_mock.call_count

    result = await _submit_url(hass, entry, NEW_URL)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure_stations"
    assert not result.get("errors")
    assert result["description_placeholders"] == {
        "missing": (
            r"- Beta \[click\]\(https\:\/\/evil\.example\) \# Big \*x\*"
            "\n- Station Gamma\n- Station 9"
        )
    }
    selector = result["data_schema"].schema[CONF_STATIONS]
    assert [option["label"] for option in selector.config["options"]] == [
        "Station Alpha",
        "Station Delta",
    ]
    assert [option["value"] for option in selector.config["options"]] == ["1", "4"]
    # Only the selected stations the new feed still has start selected
    assert result["data_schema"]({}) == {CONF_STATIONS: ["1"]}
    # Nothing is saved before the stations are chosen
    assert entry.data == {CONF_URL: GBFS_URL}
    assert entry.options == {CONF_STATIONS: ["1", "2", "3", "9"]}

    result = await _submit_stations(hass, result, ["1", "4"])
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.data == {CONF_URL: NEW_URL}
    assert entry.unique_id == NEW_URL
    assert entry.options == {CONF_STATIONS: ["1", "4"]}
    # The title stays, and the system name isn't fetched for it
    assert entry.title == "My bikes"
    requested = [str(call[1]) for call in aioclient_mock.mock_calls[before:]]
    assert not any("system_information" in url for url in requested)
    assert set(entry.runtime_data.data) == {"1", "4"}
    # The dropped stations' devices can be deleted; the kept ones can't
    removable = {}
    for station_id in ("1", "2", "3", "4"):
        device = device_registry.async_get_device_by_identifier(
            (DOMAIN, f"{entry.entry_id}_{station_id}"), entry.entry_id
        )
        assert device is not None
        removable[station_id] = await async_remove_config_entry_device(
            hass, entry, device
        )
    assert removable == {"1": False, "2": True, "3": True, "4": False}


async def test_every_station_missing(
    hass: HomeAssistant,
    hass_ws_client,
    aioclient_mock,
    mock_feeds,
    config_entry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """With no selected station left, none starts selected, and none can be kept."""
    assert await async_setup_component(hass, "config", {})
    await _set_up(hass, config_entry)
    old_devices = [
        device_registry.async_get_device_by_identifier(
            (DOMAIN, f"{config_entry.entry_id}_{station_id}"), config_entry.entry_id
        )
        for station_id in ("1", "2")
    ]
    mock_v3_feeds(
        aioclient_mock, base_url=NEW_ORIGIN, overrides=_new_feed_stations("3")
    )

    result = await _submit_url(hass, config_entry, NEW_URL)

    assert result["step_id"] == "reconfigure_stations"
    assert result["description_placeholders"] == {
        "missing": "- Station Alpha\n- Station Beta"
    }
    assert result["data_schema"]({}) == {CONF_STATIONS: []}

    result = await _submit_stations(hass, result, [])
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure_stations"
    assert result["errors"] == {CONF_STATIONS: "no_stations"}
    assert config_entry.data == {CONF_URL: GBFS_URL}
    assert config_entry.options == {CONF_STATIONS: ["1", "2"]}

    result = await _submit_stations(hass, result, ["3"])
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert config_entry.options == {CONF_STATIONS: ["3"]}
    assert config_entry.unique_id == NEW_URL
    assert (
        hass.states.get("sensor.station_alpha_bikes_available").state == "unavailable"
    )
    assert hass.states.get("sensor.estacion_gamma_bikes_available").state == "5"

    client = await hass_ws_client(hass)
    for device in old_devices:
        assert device is not None
        response = await client.remove_device(device.id)
        assert response["success"]
        assert device_registry.async_get(device.id) is None
    await hass.async_block_till_done()
    assert hass.states.get("sensor.station_alpha_bikes_available") is None
    assert entity_registry.async_get("sensor.station_alpha_bikes_available") is None


async def test_feed_taken_while_choosing_stations(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """A feed another entry takes while the station form is open can't be used."""
    mock_v3_feeds(
        aioclient_mock, base_url=NEW_ORIGIN, overrides=_new_feed_stations("3")
    )
    result = await _submit_url(hass, config_entry, NEW_URL)
    assert result["step_id"] == "reconfigure_stations"

    # Nothing marks the URL as taken, so another flow can add it meanwhile
    MockConfigEntry(
        domain=DOMAIN, data={CONF_URL: NEW_URL}, unique_id=NEW_URL
    ).add_to_hass(hass)
    result = await _submit_stations(hass, result, ["3"])

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    await hass.async_block_till_done()
    assert config_entry.data == {CONF_URL: GBFS_URL}
    assert config_entry.unique_id == GBFS_URL
    assert config_entry.options == {CONF_STATIONS: ["1", "2"]}


# --- entries that aren't loaded ---


async def _fail_old_feed(
    hass: HomeAssistant,
    aioclient_mock,
    entry: MockConfigEntry,
    state: ConfigEntryState,
) -> None:
    """Put the entry in the given state, with its old feed failing."""
    if state is ConfigEntryState.SETUP_RETRY:
        mock_v2_feeds(aioclient_mock, overrides={"station_status": FeedError(500)})
        assert not await hass.config_entries.async_setup(entry.entry_id)
        aioclient_mock.clear_requests()
    mock_v2_feeds(aioclient_mock, overrides={"gbfs": FeedError(500)})
    assert entry.state is state


@NOT_LOADED_STATES
async def test_loads_from_the_new_url(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry,
    state: ConfigEntryState,
) -> None:
    """The reload loads an entry that wasn't loaded from the new URL."""
    await _fail_old_feed(hass, aioclient_mock, config_entry, state)
    mock_v3_feeds(
        aioclient_mock,
        base_url=NEW_ORIGIN,
        overrides={"station_status": _new_feed_status(4)},
    )
    before = aioclient_mock.call_count

    result = await _submit_url(hass, config_entry, NEW_URL)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.data == {CONF_URL: NEW_URL}
    assert set(config_entry.runtime_data.data) == {"1", "2"}
    assert hass.states.get("sensor.station_alpha_bikes_available").state == "4"
    # Nothing asked the failing old host again
    requested = [str(call[1]) for call in aioclient_mock.mock_calls[before:]]
    assert requested
    assert all(url.startswith(NEW_ORIGIN) for url in requested)
    assert not any(url.startswith(ORIGIN) for url in requested)


@NOT_LOADED_STATES
async def test_missing_stations_when_not_loaded(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry,
    state: ConfigEntryState,
) -> None:
    """Without devices to name, the stations show their IDs; the entry then loads."""
    await _fail_old_feed(hass, aioclient_mock, config_entry, state)
    mock_v3_feeds(
        aioclient_mock, base_url=NEW_ORIGIN, overrides=_new_feed_stations("1", "3")
    )

    result = await _submit_url(hass, config_entry, NEW_URL)
    if state is ConfigEntryState.SETUP_RETRY:
        # The failed setup created no device either
        assert not dr.async_entries_for_config_entry(
            dr.async_get(hass), config_entry.entry_id
        )
    assert result["step_id"] == "reconfigure_stations"
    assert result["description_placeholders"] == {"missing": "- 2"}
    assert result["data_schema"]({}) == {CONF_STATIONS: ["1"]}

    result = await _submit_stations(hass, result, ["1", "3"])
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.options == {CONF_STATIONS: ["1", "3"]}
    assert set(config_entry.runtime_data.data) == {"1", "3"}
