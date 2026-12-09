"""Config flow for the GBFS integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse, urlunparse

import aiohttp

# Home Assistant 2026.3 to 2026.8 ship voluptuous; 2026.9 and later alias it to
# probatio, and type the schema parameters with probatio. mypy reads the real
# voluptuous package (installed through Home Assistant's dependencies), so it
# needs the probatio import to see the same type.
if TYPE_CHECKING:
    import probatio as vol
else:
    import voluptuous as vol

from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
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
    feed_host,
    localized_text,
    sanitize_url,
)

_LOGGER = logging.getLogger(__name__)


def _normalize_url(url: str) -> str:
    """Normalize feed URL for unique ID matching.

    The scheme and host are lowercased. The userinfo is dropped, so the same feed
    with a different login isn't configured twice. The query is kept: it can hold
    an API key, and it is part of what identifies the feed.
    """
    parts = urlparse(url)
    return urlunparse(
        parts._replace(
            scheme=parts.scheme.lower(),
            netloc=parts.netloc.rpartition("@")[2].lower(),
        )
    ).rstrip("/")


def _unique_id(url: str) -> str | None:
    """Return the entry's unique ID, or None if the URL isn't a usable feed URL."""
    if feed_host(url) is None:
        return None
    try:
        return _normalize_url(url)
    except ValueError:
        return None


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
            if (unique_id := _unique_id(url)) is None:
                errors["base"] = "invalid_url"
            else:
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()
                if self._configured_with_credentials(unique_id):
                    return self.async_abort(reason="already_configured")
                if not (error := await self._async_load_feed(url)):
                    return await self.async_step_stations()
                errors["base"] = error

        return self.async_show_form(
            step_id="user",
            data_schema=USER_SCHEMA,
            errors=errors,
            description_placeholders={"example_url": EXAMPLE_URL},
        )

    def _configured_with_credentials(self, unique_id: str) -> bool:
        """Return True if an entry's feed URL normalizes to unique_id.

        Entries made before the userinfo was dropped from the ID have it in their
        unique ID, so the same feed would otherwise be added twice. A stored URL
        the current checks reject can't match, and never raises.
        """
        return any(
            _unique_id(entry.data.get(CONF_URL, "")) == unique_id
            for entry in self._async_current_entries()
        )

    async def _async_load_feed(self, url: str) -> str | None:
        """Fetch the feed and store what the next steps need.

        Returns the error key if the feed can't be used.
        """
        session = async_get_clientsession(self.hass)
        try:
            feeds, stations = await async_fetch_stations(
                session, url, self.hass.config.language
            )
        except CannotConnect:
            return "cannot_connect"
        except InvalidFeed:
            return "invalid_feed"
        except Exception:
            # The URL can hold credentials, so log it sanitized
            _LOGGER.exception("Unexpected error fetching %s", sanitize_url(url))
            return "unknown"
        if not stations:
            return "invalid_feed"
        self._url = url
        self._stations = _station_labels(stations, self.hass.config.language)
        self._title = await self._async_system_name(session, feeds)
        return None

    async def _async_system_name(
        self, session: aiohttp.ClientSession, feeds: dict[str, str]
    ) -> str:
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


class GbfsOptionsFlow(OptionsFlowWithReload):
    """Handle GBFS options flow to add or remove stations.

    Home Assistant reloads the entry only when the saved options changed.
    """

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
