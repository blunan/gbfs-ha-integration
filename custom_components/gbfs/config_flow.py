"""Config flow for the GBFS integration."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse, urlunparse

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_STATIONS,
    CONF_URL,
    DOMAIN,
    EXAMPLE_URL,
    FEED_SYSTEM_INFORMATION,
    CannotConnect,
    GbfsError,
    InvalidFeed,
)
from .coordinator import (
    GbfsConfigEntry,
    async_fetch_json,
    async_fetch_stations,
    localized_text,
)


def _normalize_url(url: str) -> str:
    """Normalize feed URL for unique ID matching (scheme and host are lowercased)."""
    parts = urlparse(url)
    return urlunparse(
        parts._replace(scheme=parts.scheme.lower(), netloc=parts.netloc.lower())
    ).rstrip("/")


def _station_labels(
    stations: list[dict[str, Any]], language: str | None
) -> dict[str, str]:
    """Map station IDs to selector labels: the localized name, or the ID if unnamed."""
    return {
        str(station["station_id"]): localized_text(station.get("name"), language)
        or str(station["station_id"])
        for station in stations
    }


USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_URL): TextSelector(
            TextSelectorConfig(type=TextSelectorType.URL)
        ),
    }
)


def _stations_schema(
    stations: dict[str, str], selected: list[str] | None = None
) -> vol.Schema:
    """Build station selector schema ordered by name."""
    options = [
        SelectOptionDict(value=station_id, label=name)
        for station_id, name in sorted(stations.items(), key=lambda item: item[1])
    ]
    field = vol.Required(CONF_STATIONS)
    if selected is not None:
        field = vol.Required(CONF_STATIONS, default=selected)
    return vol.Schema(
        {
            field: SelectSelector(
                SelectSelectorConfig(
                    options=options,
                    multiple=True,
                    mode=SelectSelectorMode.DROPDOWN,
                    sort=False,
                )
            ),
        }
    )


class GbfsConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle GBFS config flow."""

    VERSION = 1

    def __init__(self) -> None:
        self._url: str = ""
        self._title: str = ""
        self._stations: dict[str, str] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle initial step: validate feed URL and discover stations."""
        errors: dict[str, str] = {}
        if user_input is not None:
            url = user_input[CONF_URL].strip()
            await self.async_set_unique_id(_normalize_url(url))
            self._abort_if_unique_id_configured()

            session = async_get_clientsession(self.hass)
            try:
                feeds, stations = await async_fetch_stations(
                    session, url, self.hass.config.language
                )
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidFeed:
                errors["base"] = "invalid_feed"
            else:
                if stations:
                    self._url = url
                    self._stations = _station_labels(
                        stations, self.hass.config.language
                    )
                    self._title = await self._async_system_name(session, feeds)
                    return await self.async_step_stations()
                errors["base"] = "invalid_feed"

        return self.async_show_form(
            step_id="user",
            data_schema=USER_SCHEMA,
            errors=errors,
            description_placeholders={"example_url": EXAMPLE_URL},
        )

    async def _async_system_name(self, session: Any, feeds: dict[str, str]) -> str:
        """Fetch system name for the entry title."""
        if url := feeds.get(FEED_SYSTEM_INFORMATION):
            try:
                data = (await async_fetch_json(session, url)).get("data")
            except GbfsError:
                data = None
            if isinstance(data, dict) and (
                name := localized_text(data.get("name"), self.hass.config.language)
            ):
                return name
        return urlparse(self._url).hostname or "GBFS"

    async def async_step_stations(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle station selection step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_STATIONS]:
                return self.async_create_entry(
                    title=self._title,
                    data={CONF_URL: self._url},
                    options={CONF_STATIONS: user_input[CONF_STATIONS]},
                )
            errors[CONF_STATIONS] = "no_stations"
        return self.async_show_form(
            step_id="stations",
            data_schema=_stations_schema(self._stations),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: GbfsConfigEntry) -> GbfsOptionsFlow:
        return GbfsOptionsFlow()


class GbfsOptionsFlow(OptionsFlow):
    """Handle GBFS options flow to add or remove stations."""

    def __init__(self) -> None:
        self._stations: dict[str, str] | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        # Fetch the feed instead of using the loaded coordinator: there is none
        # while the entry isn't loaded, which is when the selection may need fixing.
        if self._stations is None:
            language = self.hass.config.language
            try:
                _, stations = await async_fetch_stations(
                    async_get_clientsession(self.hass),
                    self.config_entry.data[CONF_URL],
                    language,
                )
            except CannotConnect:
                return self.async_abort(reason="cannot_connect")
            except InvalidFeed:
                return self.async_abort(reason="invalid_feed")
            if not stations:
                return self.async_abort(reason="invalid_feed")
            self._stations = _station_labels(stations, language)

        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_STATIONS]:
                return self.async_create_entry(
                    data={CONF_STATIONS: user_input[CONF_STATIONS]}
                )
            errors[CONF_STATIONS] = "no_stations"

        # Retired stations are neither offered nor preselected
        selected = [
            station_id
            for station_id in self.config_entry.options.get(CONF_STATIONS, [])
            if station_id in self._stations
        ]
        return self.async_show_form(
            step_id="init",
            data_schema=_stations_schema(self._stations, selected),
            errors=errors,
        )
