"""Config flow for the GBFS integration."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse, urlunparse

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
from homeassistant.helpers import device_registry as dr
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
from .entity import station_identifier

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


# Every ASCII punctuation character can be backslash-escaped in Markdown
_MARKDOWN_SPECIAL = re.compile(r"[!-/:-@\[-`{-~]")


def _markdown_text(text: str) -> str:
    """Return text that the frontend's Markdown renders as typed, on one line.

    Device names come from the feed or the user, so they can't be allowed to
    form a link, an image or a heading.
    """
    return _MARKDOWN_SPECIAL.sub(r"\\\g<0>", " ".join(text.split()))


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
        self._feeds: dict[str, str] = {}
        self._stations: dict[str, str] = {}
        # Reconfigure only: the unique ID of the new URL, and the selected stations
        # that the new feed doesn't publish
        self._new_unique_id: str = ""
        self._missing: list[str] = []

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
                    self._title = await self._async_system_name()
                    # Another flow can take the feed during the fetches. Submitting
                    # the stations checks again and prevents the duplicate; this
                    # check skips a form that can only fail.
                    self._abort_if_unique_id_configured()
                    if self._configured_with_credentials(unique_id):
                        return self.async_abort(reason="already_configured")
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

    def _configured_by_another_entry(
        self, entry: GbfsConfigEntry, unique_id: str
    ) -> bool:
        """Return True if an entry other than this one is the feed with unique_id.

        The reconfigured entry is skipped: it has the ID when the URL is unchanged,
        and a legacy ID with userinfo may normalize to the new one. Ignored entries
        count, since Home Assistant would give two entries the same unique ID.
        """
        return any(
            unique_id == other.unique_id
            or unique_id == _unique_id(other.data.get(CONF_URL, ""))
            for other in self._async_current_entries(include_ignore=True)
            if other.entry_id != entry.entry_id
        )

    async def _async_load_feed(self, url: str) -> str | None:
        """Fetch the feed and store the stations and URL the next steps need.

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
        self._feeds = feeds
        self._stations = _station_labels(stations, self.hass.config.language)
        return None

    async def _async_system_name(self) -> str:
        """Fetch system name for the entry title."""
        if url := self._feeds.get(FEED_SYSTEM_INFORMATION):
            try:
                data = (
                    await async_fetch_json(async_get_clientsession(self.hass), url)
                ).get("data")
            except GbfsError:
                data = None
            # A name of only whitespace is as good as none
            if isinstance(data, dict) and (
                name := (
                    localized_text(data.get("name"), self.hass.config.language) or ""
                ).strip()
            ):
                return name
        return feed_host(self._url) or "GBFS"

    async def async_step_stations(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle station selection step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            # Another flow can take the feed while this form is open. Home Assistant
            # replaces an entry with the same ID instead of refusing it, and can't
            # see a legacy ID with userinfo.
            self._abort_if_unique_id_configured()
            if self._configured_with_credentials(self.unique_id or ""):
                return self.async_abort(reason="already_configured")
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

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the feed URL of an entry, keeping the stations that carry over.

        Works when the entry isn't loaded: the old URL is often why it isn't. The
        title stays, since the user may have renamed the entry.
        """
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            url = user_input[CONF_URL].strip()
            if (unique_id := _unique_id(url)) is None:
                errors["base"] = "invalid_url"
            elif self._configured_by_another_entry(entry, unique_id):
                return self.async_abort(reason="already_configured")
            elif error := await self._async_load_feed(url):
                errors["base"] = error
            elif self._configured_by_another_entry(entry, unique_id):
                # Added while the feed was being fetched. The first check only spares
                # a request.
                return self.async_abort(reason="already_configured")
            else:
                self._new_unique_id = unique_id
                self._missing = [
                    station_id
                    for station_id in entry.options.get(CONF_STATIONS, [])
                    if station_id not in self._stations
                ]
                if not self._missing:
                    return self.async_update_reload_and_abort(
                        entry, unique_id=unique_id, data_updates={CONF_URL: url}
                    )
                return await self.async_step_reconfigure_stations()

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                USER_SCHEMA, user_input or entry.data
            ),
            errors=errors,
            description_placeholders={"example_url": EXAMPLE_URL},
        )

    async def async_step_reconfigure_stations(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the stations again, after the new feed dropped selected ones."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            if self._configured_by_another_entry(entry, self._new_unique_id):
                # Added while this form was open; nothing marks the URL as taken
                return self.async_abort(reason="already_configured")
            if user_input[CONF_STATIONS]:
                return self.async_update_reload_and_abort(
                    entry,
                    unique_id=self._new_unique_id,
                    data_updates={CONF_URL: self._url},
                    options={CONF_STATIONS: user_input[CONF_STATIONS]},
                )
            errors[CONF_STATIONS] = "no_stations"

        selected = [
            station_id
            for station_id in entry.options.get(CONF_STATIONS, [])
            if station_id in self._stations
        ]
        return self.async_show_form(
            step_id="reconfigure_stations",
            data_schema=_stations_schema(self._stations, selected),
            errors=errors,
            description_placeholders={"missing": self._missing_names(entry)},
        )

    def _missing_names(self, entry: GbfsConfigEntry) -> str:
        """List the names of the selected stations the new feed lacks, as Markdown.

        The names come from the device registry, so they are the ones the user
        sees, including a rename, and they are there when the entry isn't loaded.
        A station with no device yet shows its ID.
        """
        # Listing the entry's devices works on every supported Home Assistant:
        # async_get_device is deprecated and its replacement is newer than 2026.3
        devices = {
            identifier: device
            for device in dr.async_entries_for_config_entry(
                dr.async_get(self.hass), entry.entry_id
            )
            for domain, identifier in device.identifiers
            if domain == DOMAIN
        }
        names = []
        for station_id in self._missing:
            device = devices.get(station_identifier(entry.entry_id, station_id))
            name = (device and (device.name_by_user or device.name)) or station_id
            names.append(f"- {_markdown_text(name)}")
        return "\n".join(names)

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
            except Exception:
                # The URL can hold credentials, so log it sanitized
                _LOGGER.exception(
                    "Unexpected error fetching %s",
                    sanitize_url(self.config_entry.data[CONF_URL]),
                )
                return self.async_abort(reason="unknown")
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
