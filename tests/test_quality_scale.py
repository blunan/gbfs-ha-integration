"""Tests for the icon, translation and platform metadata of the integration."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

import pytest

from custom_components.gbfs import binary_sensor, sensor
from custom_components.gbfs.const import DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, translation
from homeassistant.helpers.icon import async_get_icons

COMPONENT = Path(sensor.__file__).parent
PLACEHOLDER = re.compile(r"\{(\w+)\}")
TRANSLATION_FILES = (
    "strings.json",
    "translations/en.json",
    "translations/es.json",
    "translations/es-419.json",
)


def _load(name: str) -> dict[str, Any]:
    return json.loads((COMPONENT / name).read_text(encoding="utf-8"))


def _leaves(node: Any, path: tuple[str, ...] = ()) -> dict[tuple[str, ...], str]:
    """Flatten nested dicts into {key path: string value}."""
    if isinstance(node, dict):
        return {
            leaf: value
            for key, child in node.items()
            for leaf, value in _leaves(child, (*path, key)).items()
        }
    return {path: node}


# --- icons ---


def test_every_entity_has_an_icon() -> None:
    """icons.json covers exactly the translation keys the platforms create."""
    icons = _load("icons.json")["entity"]

    assert set(icons["sensor"]) == {d.translation_key for d in sensor.SENSORS}
    assert set(icons["binary_sensor"]) == {
        d.translation_key for d in binary_sensor.BINARY_SENSORS
    }
    assert set(icons) == {"sensor", "binary_sensor"}


def test_descriptions_set_no_icon() -> None:
    """Icons come from icons.json, not from the entity descriptions."""
    for description in (*sensor.SENSORS, *binary_sensor.BINARY_SENSORS):
        assert not description.icon, description.key


def test_icon_names_follow_the_hassfest_rules() -> None:
    """Icons are Material Design Icons, and a state icon differs from the default."""
    for platform, entities in _load("icons.json")["entity"].items():
        for key, icon in entities.items():
            assert icon["default"].startswith("mdi:"), (platform, key)
            for state, state_icon in icon.get("state", {}).items():
                assert state_icon.startswith("mdi:"), (platform, key, state)
                assert state_icon != icon["default"], (platform, key, state)


def test_icon_choices() -> None:
    """Pin every icon, so a swapped or changed one fails."""
    icons = _load("icons.json")["entity"]

    assert {key: icon["default"] for key, icon in icons["sensor"].items()} == {
        "bikes_available": "mdi:bicycle",
        "ebikes_available": "mdi:bicycle-electric",
        "bikes_disabled": "mdi:wrench",
        "docks_available": "mdi:parking",
        "docks_disabled": "mdi:cancel",
        "occupancy": "mdi:gauge",
        "last_reported": "mdi:clock-outline",
    }
    assert not any("state" in icon for icon in icons["sensor"].values())
    # (default, on, off): the default shows while the state is unknown
    assert {
        key: (icon["default"], icon["state"]["on"], icon["state"]["off"])
        for key, icon in icons["binary_sensor"].items()
        if set(icon["state"]) == {"on", "off"}
    } == {
        "is_renting": ("mdi:bicycle", "mdi:bike-fast", "mdi:close-circle-outline"),
        "is_returning": (
            "mdi:parking",
            "mdi:map-marker-check-outline",
            "mdi:map-marker-remove-outline",
        ),
    }


async def test_icons_load_in_home_assistant(hass: HomeAssistant) -> None:
    """Home Assistant serves icons.json as the integration's entity icons."""
    icons = await async_get_icons(hass, "entity", [DOMAIN])

    assert icons[DOMAIN] == _load("icons.json")["entity"]


# --- translations ---


def test_translation_files_match() -> None:
    """strings.json, English and Spanish have the same keys and placeholders."""
    # Home Assistant loads translations/en.json, not strings.json
    assert _load("translations/en.json") == _load("strings.json")
    reference = _leaves(_load("strings.json"))
    assert any(path[0] == "exceptions" for path in reference)

    for name in TRANSLATION_FILES[1:]:
        leaves = _leaves(_load(name))
        assert set(leaves) == set(reference), name
        for path, text in leaves.items():
            assert set(PLACEHOLDER.findall(text)) == set(
                PLACEHOLDER.findall(reference[path])
            ), (name, path)


def test_es_419_matches_es() -> None:
    """The es-419 translation is a copy of es."""
    # Both are Latin American Spanish today and must be edited together; if es-419 wording ever needs to differ, change this test.
    assert (COMPONENT / "translations/es-419.json").read_bytes() == (
        COMPONENT / "translations/es.json"
    ).read_bytes()


async def test_es_419_translations_load(hass: HomeAssistant) -> None:
    """Home Assistant doesn't fall back from es-419 to es, so es-419 needs its own file."""
    prefix = f"component.{DOMAIN}"
    expected = {
        "entity": (f"{prefix}.entity.sensor.bikes_available.name", "Bicis disponibles"),
        "config": (
            f"{prefix}.config.error.no_stations",
            "Selecciona al menos una estación",
        ),
        "options": (
            f"{prefix}.options.error.no_stations",
            "Selecciona al menos una estación",
        ),
        "exceptions": (
            f"{prefix}.exceptions.cannot_connect.message",
            "No se pudo conectar al feed: {error}",
        ),
    }
    for category, (key, text) in expected.items():
        translations = await translation.async_get_translations(
            hass, "es-419", category, {DOMAIN}
        )
        assert translations[key] == text


def test_exceptions_carry_the_error_detail() -> None:
    """Every exception message shows the detail of the error behind it."""
    for name in TRANSLATION_FILES:
        for key, text in _load(name)["exceptions"].items():
            assert PLACEHOLDER.findall(text["message"]) == ["error"], (name, key)


# --- platforms ---


@pytest.mark.parametrize("platform", [sensor, binary_sensor])
def test_parallel_updates(platform: Any) -> None:
    """The coordinator does the I/O, so entities update without a limit."""
    assert platform.PARALLEL_UPDATES == 0


async def test_occupancy_display_precision(
    hass: HomeAssistant,
    mock_feeds,
    config_entry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Occupancy is shown with one decimal; the other counts keep none."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    occupancy = entity_registry.async_get("sensor.station_alpha_occupancy")
    assert occupancy.platform == DOMAIN
    assert occupancy.options["sensor"]["suggested_display_precision"] == 1
    bikes = entity_registry.async_get("sensor.station_alpha_bikes_available")
    assert "suggested_display_precision" not in bikes.options.get("sensor", {})
