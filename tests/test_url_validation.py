"""Tests of feed URL validation, the internal-address guard and credential redaction."""

from __future__ import annotations

import json
import logging
from typing import Any
from unittest.mock import Mock, patch
from urllib.parse import urlparse, urlunparse

import aiohttp
from aiohttp.client_reqrep import ConnectionKey
import pytest
from pytest_homeassistant.common import MockConfigEntry
from yarl import URL

from custom_components.gbfs.config_flow import _normalize_url, _unique_id
from custom_components.gbfs.const import (
    CONF_STATIONS,
    CONF_URL,
    DOMAIN,
    CannotConnect,
    InvalidFeed,
)
from custom_components.gbfs.coordinator import (
    REQUEST_TIMEOUT,
    _is_internal_host,
    async_fetch_json,
    feed_host,
    resolve_feeds,
    sanitize_url,
)
from custom_components.gbfs.diagnostics import async_get_config_entry_diagnostics
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from .conftest import (
    DISCOVERY_PATH,
    FEED_BASE_V3,
    GBFS_URL,
    GBFS_URL_V3,
    ORIGIN,
    SMALL_FEED_CAP,
    FeedError,
    FeedOverride,
    FeedText,
    finish_user_flow,
    json_body,
    load_json_fixture,
    mock_v2_feeds,
    mock_v3_feeds,
)

# Every fixture is under the lowered cap; the "too_large" failure mode is over it
pytestmark = pytest.mark.usefixtures("small_feed_cap")

PASSWORD = "pa55word"
SECRET = "t0psecret"
PLACEHOLDER = "<invalid URL>"

# Required feeds: a bad URL for either one makes the whole feed unusable
REQUIRED_FEEDS = ["station_information", "station_status"]

# URLs aiohttp can't request, as a sub-feed lists them
UNUSABLE_URLS = [
    pytest.param("/gbfs/en/station_status.json", id="relative"),
    pytest.param("gbfs/en/station_status.json", id="relative_no_slash"),
    pytest.param("//gbfs.example.com/gbfs/en/station_status.json", id="no_scheme"),
    pytest.param("ftp://gbfs.example.com/gbfs/en/station_status.json", id="ftp"),
    pytest.param("file:///etc/passwd", id="file"),
    pytest.param("https:///gbfs/en/station_status.json", id="no_host"),
    pytest.param("http://[::1", id="unbalanced_bracket"),
    pytest.param("https://gbfs.example.com:99999/x.json", id="bad_port"),
    pytest.param("", id="empty"),
    pytest.param(
        f"ftp://user:{PASSWORD}@gbfs.example.com/x?key={SECRET}", id="ftp_credentials"
    ),
]

# Hosts that must never be fetched when a public feed lists them
INTERNAL_HOSTS = [
    "127.0.0.1",
    "[::1]",
    "0.0.0.0",
    "169.254.169.254",
    "10.0.0.1",
    "192.168.1.10",
    "[fe80::1]",
    "[::ffff:127.0.0.1]",
    # A zone ends the address's public claim, whatever the address is
    "[2606:4700:4700::1111%25eth0]",
    "[64:ff9b::8.8.8.8%25eth0]",
    "127.1",
    "2130706433",
    "0x7f.0.0.1",
    "0177.0.0.1",
    "localhost",
    "localhost.",
    "foo.localhost",
    "supervisor",
    "homeassistant:8123",
    "nas.local",
    "x.internal",
    "router.lan",
    "hub.home.arpa",
    "127.0x1",
    "[::7f00:1]",
    "[::ffff:0:127.0.0.1]",
    "[fec0::1]",
    "224.0.0.1",
    "[ff02::1]",
    "[64:ff9b::e000:1]",
    "[::224.0.0.1]",
    "[::ffff:0:224.0.0.1]",
    "localhost.localdomain",
    "nas.home",
]

# The lists above run through the pure functions (_is_internal_host, feed_host,
# _unique_id, resolve_feeds and the yarl parity test). A test that boots hass
# needs one value per call site and branch: the guard has a single decision per
# host, and a URL is unusable for one reason whatever it looks like.
# An IPv4 private literal, and an IPv4 address embedded in an IPv6 literal
GUARDED_HOSTS = [
    pytest.param("192.168.1.10", id="ipv4_private"),
    pytest.param("[::ffff:127.0.0.1]", id="ipv6_embedded"),
]
UNUSABLE_URL = "/gbfs/en/station_status.json"


def _feed_urls(doc: dict[str, Any], **urls: str) -> dict[str, Any]:
    """Return doc with the URL of the named feeds replaced, in every language."""
    data = doc["data"]
    blocks = [data] if isinstance(data.get("feeds"), list) else data.values()
    for block in blocks:
        for feed in block["feeds"]:
            if feed["name"] in urls:
                feed["url"] = urls[feed["name"]]
    return doc


def _discovery(**urls: str) -> dict[str, Any]:
    """The GBFS 2.x fixture discovery document with some feed URLs replaced."""
    return _feed_urls(load_json_fixture("gbfs.json"), **urls)


async def _start_flow(hass: HomeAssistant, url: str) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: url}
    )


def _add_entry(hass: HomeAssistant, url: str) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Example Bikes",
        data={CONF_URL: url},
        options={CONF_STATIONS: ["1", "2"]},
        unique_id=_normalize_url(url),
    )
    entry.add_to_hass(hass)
    return entry


def _requested(aioclient_mock) -> list[str]:
    return [str(call[1]) for call in aioclient_mock.mock_calls]


# --- sanitize_url ---


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        pytest.param(
            f"https://user:{PASSWORD}@gbfs.example.com/gbfs.json",
            "https://gbfs.example.com/gbfs.json",
            id="userinfo",
        ),
        pytest.param(
            f"https://{PASSWORD}@gbfs.example.com/gbfs.json",
            "https://gbfs.example.com/gbfs.json",
            id="user_only",
        ),
        pytest.param(
            f"https://a@{PASSWORD}@gbfs.example.com/x",
            "https://gbfs.example.com/x",
            id="at_sign_in_userinfo",
        ),
        pytest.param(
            f"https://gbfs.example.com/gbfs.json?key={SECRET}&lang=en",
            "https://gbfs.example.com/gbfs.json?key=***&lang=***",
            id="query_values_masked",
        ),
        pytest.param(
            f"https://gbfs.example.com/gbfs.json?{SECRET}",
            "https://gbfs.example.com/gbfs.json?***",
            id="bare_query_token",
        ),
        pytest.param(
            "https://gbfs.example.com/gbfs.json?key=",
            "https://gbfs.example.com/gbfs.json?key=***",
            id="empty_value",
        ),
        pytest.param(
            f"https://gbfs.example.com/gbfs.json?next=https://x/?k={SECRET}",
            "https://gbfs.example.com/gbfs.json?next=***",
            id="url_in_query",
        ),
        pytest.param(
            f"https://gbfs.example.com/gbfs.json#{SECRET}",
            "https://gbfs.example.com/gbfs.json",
            id="fragment",
        ),
        pytest.param(
            f"https://u:{PASSWORD}@gbfs.example.com:8443/a/b.json?k={SECRET}#f",
            "https://gbfs.example.com:8443/a/b.json?k=***",
            id="everything",
        ),
        pytest.param(
            "https://gbfs.example.com:8443/gbfs/en/station_status.json",
            "https://gbfs.example.com:8443/gbfs/en/station_status.json",
            id="clean_unchanged",
        ),
        pytest.param("/gbfs/en/x.json", "/gbfs/en/x.json", id="relative_unchanged"),
        pytest.param("", "", id="empty"),
        pytest.param(
            f"https://gbfs.example.com/gbfs.json?{SECRET};k=v",
            "https://gbfs.example.com/gbfs.json?***;k=***",
            id="semicolon_bare_token",
        ),
        pytest.param(
            "https://gbfs.example.com/gbfs.json?a=1;b=2",
            "https://gbfs.example.com/gbfs.json?a=***;b=***",
            id="semicolon_pairs",
        ),
        pytest.param(
            "https://gbfs.example.com/gbfs.json?a=1&b=2",
            "https://gbfs.example.com/gbfs.json?a=***&b=***",
            id="ampersand_pairs",
        ),
        pytest.param(
            f"https://gbfs.example.com/gbfs.json?a=1&b=2;{SECRET}",
            "https://gbfs.example.com/gbfs.json?a=***&b=***;***",
            id="mixed_separators",
        ),
        pytest.param(
            "https://gbfs.example.com/gbfs.json?a=1;;&b=2&",
            "https://gbfs.example.com/gbfs.json?a=***&b=***",
            id="empty_pairs_dropped",
        ),
        pytest.param(
            "https://gbfs.example.com/gbfs.json?;a=1",
            "https://gbfs.example.com/gbfs.json?a=***",
            id="leading_separator",
        ),
        pytest.param(
            "https://gbfs.example.com/gbfs.json?&;&",
            "https://gbfs.example.com/gbfs.json",
            id="only_separators",
        ),
        pytest.param(
            "http://[64:ff9b::8.8.8.8%25eth0]/gbfs.json?key=x",
            "http://[64:ff9b::8.8.8.8%25eth0]/gbfs.json?key=***",
            id="zoned_ipv6_host",
        ),
        pytest.param(
            "https://gbfs.example.com/gbfs.json?==x",
            "https://gbfs.example.com/gbfs.json?=***",
            id="empty_key",
        ),
    ],
)
def test_sanitize_url(url: str, expected: str) -> None:
    """The userinfo and fragment go, query values are masked, the rest stays."""
    assert sanitize_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("http://[::1", id="unbalanced_bracket"),
        # A "/" in the password cuts the netloc short and leaves the "@" in the path
        pytest.param(f"https://user:{PASSWORD}/x@gbfs.example.com/", id="slash_in_pw"),
        # The same cut after a numeric or empty port, which parses as a valid port
        pytest.param(
            f"https://alice:1234/{SECRET}@gbfs.example.com/gbfs.json",
            id="slash_in_pw_numeric",
        ),
        pytest.param(
            f"https://alice:/{SECRET}@gbfs.example.com/gbfs.json",
            id="slash_in_pw_empty",
        ),
        pytest.param("https://gbfs.example.com/a@b/gbfs.json", id="at_sign_in_path"),
        # The "@" that ends the userinfo lands after a "/", "?" or "#" cut
        pytest.param(
            f"https://alice:1234?{SECRET}@gbfs.example.com/", id="at_sign_in_query"
        ),
        pytest.param(
            f"https://alice:1234#{SECRET}@gbfs.example.com/", id="at_sign_in_fragment"
        ),
        pytest.param(
            f"https://gbfs.example.com/gbfs.json?k={SECRET}@x",
            id="at_sign_in_query_value",
        ),
        pytest.param(
            f"https://alice:1234/{SECRET}?x@gbfs.example.com/gbfs.json",
            id="cut_at_slash_then_query",
        ),
        pytest.param(
            f"https://alice:1234/{SECRET}#x@gbfs.example.com/",
            id="cut_at_slash_then_fragment",
        ),
        pytest.param(
            f"https://alice:?{SECRET}=x@gbfs.example.com/", id="cut_key_in_query"
        ),
        pytest.param(f"https://{SECRET}?en@gbfs.example.com/", id="cut_in_user"),
        pytest.param("https://u:p@ss/x?y@gbfs.example.com/", id="cut_after_userinfo"),
        # Defense in depth: a malformed port stays out of the logs
        pytest.param("https://h.example:99999/gbfs.json", id="port_out_of_range"),
        pytest.param("https://h.example:abc/gbfs.json", id="port_not_a_number"),
        pytest.param("https://gbfs.example.com/\x1b[31m", id="control_character"),
        pytest.param("https://gbfs.example.com/ x", id="line_separator"),
        pytest.param(None, id="none"),
        pytest.param(7, id="int"),
        pytest.param(b"https://gbfs.example.com/", id="bytes"),
    ],
)
def test_sanitize_url_never_raises(url: Any) -> None:
    """Input that can't be parsed or shown gives a placeholder."""
    assert sanitize_url(url) == PLACEHOLDER


def test_sanitize_url_drops_line_breaks() -> None:
    """A feed can't forge a log line with a line break in a URL."""
    assert "\n" not in sanitize_url("https://gbfs.example.com/a\nERROR forged")


# --- _is_internal_host ---


@pytest.mark.parametrize(
    "host",
    [
        # IP literals that aren't globally routable
        "127.0.0.1",
        "::1",
        "0.0.0.0",
        "::",
        "169.254.169.254",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.10",
        "100.64.0.1",
        "192.0.2.1",
        "fe80::1",
        "fe80::1%eth0",
        "fc00::1",
        # A zone is a local interface, so a global address with one isn't public
        "2606:4700:4700::1111%eth0",
        "2606:4700:4700::1111%1",
        "64:ff9b::808:808%eth0",
        "::ffff:8.8.8.8%eth0",
        "2001:db8::1",
        # IPv4 embedded in an IPv6 literal
        "::ffff:127.0.0.1",
        "::ffff:7f00:1",
        "64:ff9b::7f00:1",
        "::7f00:1",
        "::127.0.0.1",
        "::a00:1",
        "::ffff:0:127.0.0.1",
        "::ffff:0:a00:1",
        "64:ff9b::a9fe:a9fe",
        # Site-local and multicast
        "fec0::1",
        "224.0.0.1",
        "239.255.255.250",
        "ff02::1",
        "ff05::2",
        # Multicast IPv4 embedded in an IPv6 literal
        "64:ff9b::e000:1",
        "::224.0.0.1",
        "::ffff:0:224.0.0.1",
        "::ffff:224.0.0.1",
        "2002:7f00:1::",
        "2001:0:4136:e378:8000:63bf:80ff:fffe",
        # Forms a resolver can read as IPv4
        "127.1",
        "2130706433",
        "0x7f.0.0.1",
        "0177.0.0.1",
        "1.2.3.4.5",
        "127.0x1",
        "1.2.0x3",
        # Local names
        "localhost",
        "localhost.",
        "LOCALHOST",
        "foo.localhost",
        "supervisor",
        "homeassistant",
        "nas.local",
        "NAS.Local.",
        "x.internal",
        "router.lan",
        "hub.home.arpa",
        "localhost.localdomain",
        "nas.home",
        "x.localdomain",
        # Not a name
        "",
        "a..b",
    ],
)
def test_is_internal_host(host: str) -> None:
    assert _is_internal_host(host) is True


@pytest.mark.parametrize(
    "host",
    [
        "gbfs.citibikenyc.com",
        "gbfs.lyft.com",
        "GBFS.Lyft.com.",
        "1.1.1.1",
        "8.8.8.8",
        "2606:4700::1111",
        "64:ff9b::808:808",
        "::808:808",
        "::ffff:0:808:808",
        "::ffff:8.8.8.8",
        "2001:4860:4860::8888",
        "xn--mnchen-3ya.de",
        # Only a whole label or suffix counts
        "notlocal.com",
        "internal.example.com",
        "localhost.example.com",
        "mylan.com",
        "home.arpa.example.com",
        "home.example.com",
        "gohome.com",
        "localdomain.example.com",
    ],
)
def test_is_public_host(host: str) -> None:
    assert _is_internal_host(host) is False


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("http://[2606:4700:4700::1111%25eth0]/gbfs.json", "2606:4700:4700::1111%eth0"),
        ("http://[64:ff9b::8.8.8.8%25eth0]/gbfs.json", "64:ff9b::808:808%eth0"),
        ("http://[fe80::1%25eth0]/gbfs.json", "fe80::1%eth0"),
    ],
)
def test_zoned_ipv6_url_is_internal(url: str, host: str) -> None:
    """A URL with a zone ("%25" escapes the "%") gives the guard the zoned host.

    Without the zone rule, ipaddress would call the first two global.
    """
    assert feed_host(url) == host
    assert _is_internal_host(host) is True


@pytest.mark.parametrize("host", INTERNAL_HOSTS)
def test_guard_hosts_match_yarl(host: str) -> None:
    """The host aiohttp connects to, as yarl reports it, is judged internal."""
    url = f"http://{host}/x"
    assert _is_internal_host(URL(url).host) is True
    # feed_host hands the guard that same host
    assert feed_host(url) == URL(url).host


@pytest.mark.parametrize("url", UNUSABLE_URLS)
def test_feed_host_rejects_unusable_urls(url: str) -> None:
    assert feed_host(url) is None


@pytest.mark.parametrize("url", UNUSABLE_URLS)
def test_unique_id_rejects_unusable_urls(url: str) -> None:
    """The user and reconfigure flows turn a None unique ID into invalid_url."""
    assert _unique_id(url) is None


# --- resolve_feeds ---


@pytest.mark.parametrize("url", UNUSABLE_URLS)
@pytest.mark.parametrize("feed", REQUIRED_FEEDS)
def test_resolve_feeds_unusable_required_url(feed: str, url: str) -> None:
    """A required feed without a usable URL makes the feed invalid."""
    with pytest.raises(InvalidFeed, match=f"The URL of {feed} is not usable"):
        resolve_feeds(_discovery(**{feed: url}), "en", GBFS_URL)


@pytest.mark.parametrize("url", UNUSABLE_URLS)
def test_resolve_feeds_skips_unusable_optional_url(
    url: str, caplog: pytest.LogCaptureFixture
) -> None:
    """An unusable URL for an optional feed is dropped, with a debug log."""
    caplog.set_level(logging.DEBUG)
    feeds = resolve_feeds(_discovery(system_information=url), "en", GBFS_URL)

    assert set(feeds) == set(REQUIRED_FEEDS)
    assert "Skipping feed system_information: unusable URL" in caplog.text


@pytest.mark.parametrize("host", INTERNAL_HOSTS)
@pytest.mark.parametrize("feed", REQUIRED_FEEDS)
def test_resolve_feeds_rejects_internal_required(feed: str, host: str) -> None:
    """A public feed can't point a required feed at an internal host."""
    url = f"http://{host}/gbfs/en/{feed}.json"
    with pytest.raises(InvalidFeed, match="is on an internal address"):
        resolve_feeds(_discovery(**{feed: url}), "en", GBFS_URL)


@pytest.mark.parametrize("host", INTERNAL_HOSTS)
def test_resolve_feeds_skips_internal_optional(
    host: str, caplog: pytest.LogCaptureFixture
) -> None:
    """An optional feed on an internal host is dropped, with a warning."""
    url = f"http://{host}/gbfs/en/system_information.json"
    feeds = resolve_feeds(_discovery(system_information=url), "en", GBFS_URL)

    assert set(feeds) == set(REQUIRED_FEEDS)
    assert "Skipping feed system_information" in caplog.text
    assert f"{url} is on an internal address" in caplog.text


@pytest.mark.parametrize(
    "discovery_url",
    [
        "http://192.168.1.10/gbfs.json",
        "http://gbfs.local/gbfs.json",
        "http://localhost:8123/gbfs.json",
        "http://supervisor/gbfs.json",
    ],
)
def test_resolve_feeds_internal_discovery_allows_internal(discovery_url: str) -> None:
    """A feed served on the user's own network may list internal feeds."""
    doc = _discovery(
        station_status="http://127.0.0.1/s.json",
        system_information="http://nas.local/i.json",
    )
    feeds = resolve_feeds(doc, "en", discovery_url)
    assert feeds["station_status"] == "http://127.0.0.1/s.json"
    assert feeds["system_information"] == "http://nas.local/i.json"


@pytest.mark.parametrize(
    "discovery_url",
    ["https://1.1.1.1/gbfs.json", "https://gbfs.example.com/gbfs.json", "not a url"],
    ids=["public_ip", "public_name", "unparsable"],
)
def test_resolve_feeds_public_discovery_guards(discovery_url: str) -> None:
    """A public (or unusable) discovery URL gets the guard."""
    with pytest.raises(InvalidFeed, match="internal address"):
        resolve_feeds(
            _discovery(station_status="http://127.0.0.1/s.json"), "en", discovery_url
        )


def test_resolve_feeds_keeps_http_in_https_discovery() -> None:
    """Real systems list http:// feeds in an https:// file: they stay allowed."""
    url = "http://gbfs.example.com/gbfs/en/station_status.json"
    feeds = resolve_feeds(_discovery(station_status=url), "en", GBFS_URL)
    assert feeds["station_status"] == url


def test_resolve_feeds_returns_original_urls() -> None:
    """The URLs come back as published, not as the parser normalizes them."""
    url = "HTTPS://GBFS.Example.com:443/gbfs/en/../en/station_status.json?b=2&a=1"
    feeds = resolve_feeds(_discovery(station_status=url), "en", GBFS_URL)
    assert feeds["station_status"] == url


def test_resolve_feeds_error_has_no_credentials() -> None:
    """The InvalidFeed text carries neither userinfo nor query values."""
    url = f"http://user:{PASSWORD}@127.0.0.1/s.json?key={SECRET}"
    with pytest.raises(InvalidFeed) as err:
        resolve_feeds(_discovery(station_status=url), "en", GBFS_URL)
    assert PASSWORD not in str(err.value)
    assert SECRET not in str(err.value)
    assert "http://127.0.0.1/s.json?key=***" in str(err.value)


def test_resolve_feeds_unusable_required_url_hides_credentials() -> None:
    """The InvalidFeed text for an unusable URL shows no userinfo or query value."""
    url = f"ftp://user:{PASSWORD}@gbfs.example.com/x?key={SECRET}"
    with pytest.raises(InvalidFeed) as err:
        resolve_feeds(_discovery(station_status=url), "en", GBFS_URL)
    assert str(err.value) == (
        "The URL of station_status is not usable: ftp://gbfs.example.com/x?key=***"
    )


def test_resolve_feeds_unusable_optional_url_log_hides_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The debug line for a skipped optional feed shows no credentials either."""
    caplog.set_level(logging.DEBUG)
    url = f"ftp://user:{PASSWORD}@gbfs.example.com/x?key={SECRET}"

    resolve_feeds(_discovery(system_information=url), "en", GBFS_URL)

    assert (
        "Skipping feed system_information: unusable URL ftp://gbfs.example.com/x?key=***"
        in caplog.text
    )
    _assert_no_secrets(caplog.text)


UNUSED_FEEDS = [
    pytest.param("free_bike_status", "http://127.0.0.1/x.json", id="internal"),
    pytest.param("geofencing_zones", "/relative.json", id="unusable"),
    pytest.param("system_pricing_plans", "ftp://x/y", id="ftp"),
    pytest.param(
        "gbfs_versions", f"http://u:{PASSWORD}@10.0.0.1/?k={SECRET}", id="key"
    ),
    pytest.param("line\nbreak ERROR forged", "http://127.0.0.1/", id="newline_name"),
    pytest.param("x" * 5000, "http://127.0.0.1/", id="long_name"),
]


@pytest.mark.parametrize(("name", "url"), UNUSED_FEEDS)
def test_resolve_feeds_ignores_feeds_it_doesnt_request(
    name: str, url: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A feed the integration never fetches is dropped silently, whatever its URL."""
    caplog.set_level(logging.DEBUG)
    doc = _discovery()
    doc["data"]["en"]["feeds"].append({"name": name, "url": url})

    feeds = resolve_feeds(doc, "en", GBFS_URL)

    assert set(feeds) == {*REQUIRED_FEEDS, "system_information"}
    assert caplog.records == []


def test_resolve_feeds_ignores_non_text_feed_names(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    doc = _discovery()
    doc["data"]["en"]["feeds"] += [
        {"name": ["station_status"], "url": "http://127.0.0.1/"},
        {"name": None, "url": "http://127.0.0.1/"},
        {"name": 7, "url": "http://127.0.0.1/"},
    ]

    assert set(resolve_feeds(doc, "en", GBFS_URL)) == {
        *REQUIRED_FEEDS,
        "system_information",
    }
    assert caplog.records == []


def test_resolve_feeds_ignores_entries_that_are_not_objects(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    doc = _discovery()
    doc["data"]["en"]["feeds"] += ["station_status", None, 7, ["station_status"]]

    assert set(resolve_feeds(doc, "en", GBFS_URL)) == {
        *REQUIRED_FEEDS,
        "system_information",
    }
    assert caplog.records == []


# --- async_fetch_json ---


@pytest.mark.parametrize(
    ("mock", "error", "message"),
    [
        pytest.param(
            FeedError(500),
            CannotConnect,
            f"Error querying {GBFS_URL}: 500",
            id="status",
        ),
        pytest.param(
            FeedError(
                exc=aiohttp.ClientResponseError(
                    Mock(real_url=URL(GBFS_URL)),
                    (),
                    status=503,
                    message="Service Unavailable",
                )
            ),
            CannotConnect,
            f"Error querying {GBFS_URL}: 503 Service Unavailable",
            id="status_and_reason",
        ),
        pytest.param(
            FeedError(exc=TimeoutError()),
            CannotConnect,
            f"Error querying {GBFS_URL}: TimeoutError",
            id="timeout",
        ),
        pytest.param(
            FeedError(
                exc=aiohttp.ConnectionTimeoutError(
                    f"Connection timeout to host {GBFS_URL}?key={SECRET}"
                )
            ),
            CannotConnect,
            f"Error querying {GBFS_URL}: ConnectionTimeoutError",
            id="connection_timeout_names_url",
        ),
        pytest.param(
            FeedError(exc=aiohttp.ClientError("boom")),
            CannotConnect,
            f"Error querying {GBFS_URL}: ClientError",
            id="other_client_error",
        ),
        pytest.param(
            FeedText("{not json", "application/json"),
            InvalidFeed,
            f"Invalid JSON in {GBFS_URL}",
            id="invalid_json",
        ),
        pytest.param(
            FeedText("[]", "application/json"),
            InvalidFeed,
            f"Unexpected response in {GBFS_URL}",
            id="not_an_object",
        ),
    ],
)
async def test_fetch_json_error_messages(
    fetch_session: aiohttp.ClientSession,
    aioclient_mock,
    mock: FeedOverride,
    error: type[Exception],
    message: str,
) -> None:
    """Errors read `<url>: <reason>` and name the cause by status or type."""
    mock_v2_feeds(aioclient_mock, overrides={"gbfs": mock})

    with pytest.raises(error) as err:
        await async_fetch_json(fetch_session, GBFS_URL)
    assert str(err.value) == message
    # The original error holds the raw URL, so it isn't chained
    assert err.value.__cause__ is None
    assert err.value.__suppress_context__ or err.value.__context__ is None


async def test_fetch_json_sets_the_request_timeout(
    fetch_session: aiohttp.ClientSession,
    aioclient_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A feed that never answers is cut off, not awaited."""
    mock_v2_feeds(aioclient_mock)
    sent: dict[str, Any] = {}
    get = fetch_session.get

    def spy(url: str, **kwargs: Any):
        sent.update(kwargs)
        return get(url, **kwargs)

    monkeypatch.setattr(fetch_session, "get", spy)

    await async_fetch_json(fetch_session, GBFS_URL)

    assert sent["timeout"] is REQUEST_TIMEOUT


async def test_fetch_json_connector_error_names_host_not_url(
    fetch_session: aiohttp.ClientSession, aioclient_mock
) -> None:
    """A connection failure names the host and port, which are safe to show."""
    key = ConnectionKey("gbfs.example.com", 443, True, True, None, None, None)
    error = aiohttp.ClientConnectorError(key, OSError("refused"))
    mock_v2_feeds(aioclient_mock, overrides={"gbfs": FeedError(exc=error)})

    with pytest.raises(CannotConnect, match=r"gbfs\.example\.com:443") as err:
        await async_fetch_json(fetch_session, GBFS_URL)
    assert str(err.value).startswith(f"Error querying {GBFS_URL}: Cannot connect")


# --- Config flow: user input ---


@pytest.mark.parametrize(
    "url",
    [
        "http://[::1",
        "ftp://gbfs.example.com/gbfs.json",
        "gbfs.example.com/gbfs.json",
        "https://",
        "https:///gbfs.json",
        "   ",
        "javascript:alert(1)",
        "https://gbfs.example.com:99999/gbfs.json",
    ],
)
async def test_user_step_invalid_url(hass: HomeAssistant, mock_feeds, url: str) -> None:
    """A URL that isn't an absolute http(s) URL with a host is refused unfetched."""
    result = await _start_flow(hass, url)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "invalid_url"}
    assert mock_feeds.call_count == 0

    # The same flow goes on with a valid URL
    await finish_user_flow(hass, mock_feeds, result)
    assert mock_feeds.call_count > 0


async def test_user_step_invalid_url_when_entry_exists(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """The URL is checked before the unique ID, so it can't abort as a duplicate."""
    url = "ftp://gbfs.example.com/gbfs.json"
    # An entry the old flow accepted: its unique ID is the invalid URL itself
    MockConfigEntry(
        domain=DOMAIN, data={CONF_URL: url}, unique_id=_normalize_url(url)
    ).add_to_hass(hass)

    result = await _start_flow(hass, url)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_url"}
    assert aioclient_mock.call_count == 0


LEGACY_URL = f"https://user:{PASSWORD}@gbfs.example.com/gbfs/gbfs.json"


def _add_legacy_entry(hass: HomeAssistant, url: Any) -> None:
    """An entry made before the userinfo left the unique ID, which kept it."""
    try:
        parts = urlparse(url)
        legacy_id = urlunparse(
            parts._replace(scheme=parts.scheme.lower(), netloc=parts.netloc.lower())
        ).rstrip("/")
    except ValueError, TypeError, AttributeError:
        legacy_id = f"legacy-{url!r}"
    MockConfigEntry(
        domain=DOMAIN, data={CONF_URL: url}, unique_id=legacy_id
    ).add_to_hass(hass)


@pytest.mark.parametrize(
    "typed",
    [
        GBFS_URL,
        LEGACY_URL,
        "https://other:secret@GBFS.example.com/gbfs/gbfs.json/",
    ],
    ids=["without_userinfo", "same_userinfo", "other_userinfo"],
)
async def test_user_step_duplicate_of_legacy_entry(
    hass: HomeAssistant, aioclient_mock, typed: str
) -> None:
    """The same feed typed without its userinfo is already configured."""
    _add_legacy_entry(hass, LEGACY_URL)

    result = await _start_flow(hass, typed)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert aioclient_mock.call_count == 0


async def test_user_step_duplicate_unique_id_aborts_before_fetching(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """An entry holding the feed's unique ID blocks it, whatever URL it stores."""
    MockConfigEntry(
        domain=DOMAIN,
        data={CONF_URL: "https://other.example.com/gbfs.json"},
        unique_id=GBFS_URL,
    ).add_to_hass(hass)

    result = await _start_flow(hass, GBFS_URL)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert aioclient_mock.call_count == 0


async def test_user_step_strips_the_typed_url(hass: HomeAssistant, mock_feeds) -> None:
    """Spaces around the pasted URL are dropped before it is checked and stored."""
    result = await _start_flow(hass, f"  {GBFS_URL}\t ")
    assert result["step_id"] == "stations"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: ["1"]}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_URL: GBFS_URL}
    assert result["result"].unique_id == GBFS_URL


@pytest.mark.parametrize(
    "stored",
    [
        "http://[::1",
        "ftp://gbfs.example.com/gbfs.json",
        "",
        7,
        None,
        "https://gbfs.example.com/other/gbfs.json",
    ],
    ids=["bracket", "ftp", "empty", "int", "none", "other_feed"],
)
async def test_user_step_unusable_legacy_entry_is_skipped(
    hass: HomeAssistant, mock_feeds, stored: Any
) -> None:
    """A stored URL the checks reject can't match, and doesn't break the flow."""
    _add_legacy_entry(hass, stored)

    result = await _start_flow(hass, GBFS_URL)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "stations"


async def test_user_step_entry_without_url_is_skipped(
    hass: HomeAssistant, mock_feeds
) -> None:
    """An entry with no stored URL, such as an ignored one, is skipped."""
    MockConfigEntry(domain=DOMAIN, data={}, unique_id="ignored").add_to_hass(hass)

    result = await _start_flow(hass, GBFS_URL)

    assert result["step_id"] == "stations"


def test_unique_id_value_error_is_invalid_url() -> None:
    """A URL the standard parser rejects after the feed parser accepts is invalid."""
    with patch(
        "custom_components.gbfs.config_flow._normalize_url", side_effect=ValueError
    ):
        assert _unique_id(GBFS_URL) is None


@pytest.mark.parametrize(
    "url",
    [
        GBFS_URL,
        "HTTPS://GBFS.EXAMPLE.COM/gbfs/gbfs.json/",
        "https://gbfs.example.com/gbfs/gbfs.json?lang=en",
        "http://gbfs.example.com:8080/a//b/",
        "https://Gbfs.Example.com",
        "https://gbfs.example.com/",
        "http://[::1]:8123/gbfs.json",
        "http://192.168.1.10/gbfs.json",
        "https://gbfs.example.com/a@b/gbfs.json",
        "https://gbfs.example.com/gbfs.json?mail=a@b.c",
        "https://gbfs.example.com/gbfs.json#Frag",
    ],
)
def test_normalize_url_unchanged_without_userinfo(url: str) -> None:
    """Unique IDs of existing entries depend on this output, so it can't change."""
    parts = urlparse(url)
    previous = urlunparse(
        parts._replace(scheme=parts.scheme.lower(), netloc=parts.netloc.lower())
    ).rstrip("/")
    assert _normalize_url(url) == previous


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            f"https://user:{PASSWORD}@GBFS.example.com/gbfs.json",
            "https://gbfs.example.com/gbfs.json",
        ),
        (f"https://{PASSWORD}@gbfs.example.com/", "https://gbfs.example.com"),
        (
            f"HTTPS://a@{PASSWORD}@gbfs.example.com:8443/x/?k=V",
            "https://gbfs.example.com:8443/x/?k=V",
        ),
    ],
)
def test_normalize_url_drops_userinfo(url: str, expected: str) -> None:
    assert _normalize_url(url) == expected


async def test_user_step_unexpected_error(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An unexpected error shows `unknown` and is logged, without credentials."""
    url = f"https://user:{PASSWORD}@gbfs.example.com/gbfs.json?key={SECRET}"
    with patch(
        "custom_components.gbfs.config_flow.async_fetch_stations",
        side_effect=RuntimeError("boom"),
    ):
        result = await _start_flow(hass, url)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}
    record = next(r for r in caplog.records if "Unexpected error" in r.message)
    assert record.levelno == logging.ERROR
    assert record.exc_info[0] is RuntimeError
    assert "https://gbfs.example.com/gbfs.json?key=***" in caplog.text
    assert PASSWORD not in caplog.text
    assert SECRET not in caplog.text


async def test_user_step_recovers_after_unexpected_error(
    hass: HomeAssistant, mock_feeds
) -> None:
    """The form stays open after an unexpected error."""
    with patch(
        "custom_components.gbfs.config_flow.async_fetch_stations",
        side_effect=RuntimeError("boom"),
    ):
        result = await _start_flow(hass, GBFS_URL)
    assert result["errors"] == {"base": "unknown"}

    await finish_user_flow(hass, mock_feeds, result)


# --- Unusable sub-feed URLs through the flows and setup ---


async def test_unusable_required_url_config_flow(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """An unusable required URL is invalid_feed, not cannot_connect."""
    doc = _discovery(station_information=UNUSABLE_URL)
    mock_v2_feeds(aioclient_mock, overrides={"gbfs": doc})

    result = await _start_flow(hass, GBFS_URL)
    assert result["errors"] == {"base": "invalid_feed"}
    assert _requested(aioclient_mock) == [GBFS_URL]

    await finish_user_flow(hass, aioclient_mock, result)


async def test_unusable_required_url_options_flow(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    doc = _discovery(station_status=UNUSABLE_URL)
    mock_v2_feeds(aioclient_mock, overrides={"gbfs": doc})

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "invalid_feed"
    assert _requested(aioclient_mock) == [GBFS_URL]


async def test_unusable_required_url_setup(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Setup retries with a mapped error instead of a raw aiohttp one."""
    doc = _discovery(station_status=UNUSABLE_URL)
    mock_v2_feeds(aioclient_mock, overrides={"gbfs": doc})

    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert "The URL of station_status is not usable" in caplog.text
    assert "Unexpected error" not in caplog.text
    assert _requested(aioclient_mock) == [GBFS_URL]


async def test_unusable_optional_url_config_flow(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """An unusable system_information URL is skipped: the title is the hostname."""
    doc = _discovery(system_information=UNUSABLE_URL)
    mock_v2_feeds(aioclient_mock, overrides={"gbfs": doc})

    result = await _start_flow(hass, GBFS_URL)
    assert result["step_id"] == "stations"
    assert _requested(aioclient_mock) == [
        GBFS_URL,
        f"{ORIGIN}/gbfs/en/station_information.json",
    ]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: ["1"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "gbfs.example.com"


def _only_example_host(aioclient_mock) -> bool:
    """True if every request went to the feed's own host."""
    return all(
        URL(url).host == "gbfs.example.com" for url in _requested(aioclient_mock)
    )


async def test_unusable_optional_url_setup(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry_v3,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unusable vehicle_types URL, which setup would fetch, is skipped unfetched."""
    doc = _feed_urls(load_json_fixture("gbfs_v3.json"), vehicle_types=UNUSABLE_URL)
    mock_v3_feeds(aioclient_mock, overrides={"gbfs": doc})

    assert await hass.config_entries.async_setup(config_entry_v3.entry_id)
    await hass.async_block_till_done()

    assert config_entry_v3.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.station_alpha_bikes_available").state == "9"
    assert _requested(aioclient_mock) == [
        GBFS_URL_V3,
        f"{FEED_BASE_V3}/station_information.json",
        f"{FEED_BASE_V3}/station_status.json",
    ]
    # Skipped by the URL check, not by a failed fetch
    assert "Not counting e-bikes" not in caplog.text


async def test_vehicle_types_fetched_when_usable(
    hass: HomeAssistant, aioclient_mock, mock_feeds_v3, config_entry_v3
) -> None:
    """Control for the tests above: setup does request vehicle_types."""
    assert await hass.config_entries.async_setup(config_entry_v3.entry_id)
    await hass.async_block_till_done()

    assert f"{FEED_BASE_V3}/vehicle_types.json" in _requested(aioclient_mock)


# --- The internal-address guard through the flows and setup ---


def _internal_url(host: str, feed: str) -> str:
    return f"http://{host}/gbfs/en/{feed}.json"


@pytest.mark.parametrize(
    ("feed", "host"),
    [
        pytest.param(feed, *host.values, id=host.id)
        for feed, host in zip(REQUIRED_FEEDS, GUARDED_HOSTS, strict=True)
    ],
)
async def test_guard_config_flow(
    hass: HomeAssistant, aioclient_mock, feed: str, host: str
) -> None:
    """A public feed pointing a required feed inward is invalid_feed, unfetched."""
    url = _internal_url(host, feed)
    mock_v2_feeds(aioclient_mock, overrides={"gbfs": _discovery(**{feed: url})})

    result = await _start_flow(hass, GBFS_URL)
    assert result["errors"] == {"base": "invalid_feed"}
    assert _requested(aioclient_mock) == [GBFS_URL]

    await finish_user_flow(hass, aioclient_mock, result)


@pytest.mark.parametrize("host", GUARDED_HOSTS)
async def test_guard_options_flow(
    hass: HomeAssistant, aioclient_mock, config_entry, host: str
) -> None:
    doc = _discovery(station_information=_internal_url(host, "station_information"))
    mock_v2_feeds(aioclient_mock, overrides={"gbfs": doc})

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "invalid_feed"
    assert _requested(aioclient_mock) == [GBFS_URL]


@pytest.mark.parametrize("host", GUARDED_HOSTS)
async def test_guard_setup(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry,
    caplog: pytest.LogCaptureFixture,
    host: str,
) -> None:
    """Setup retries, and nothing is requested from the internal host."""
    doc = _discovery(station_status=_internal_url(host, "station_status"))
    mock_v2_feeds(aioclient_mock, overrides={"gbfs": doc})

    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert "is on an internal address" in caplog.text
    assert "Unexpected error" not in caplog.text
    assert _requested(aioclient_mock) == [GBFS_URL]


@pytest.mark.parametrize("host", GUARDED_HOSTS)
async def test_guard_skips_optional_feed(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry_v3,
    caplog: pytest.LogCaptureFixture,
    host: str,
) -> None:
    """The vehicle_types feed, which setup fetches, is skipped on an internal host."""
    url = _internal_url(host, "vehicle_types")
    doc = _feed_urls(load_json_fixture("gbfs_v3.json"), vehicle_types=url)
    mock_v3_feeds(aioclient_mock, overrides={"gbfs": doc})

    assert await hass.config_entries.async_setup(config_entry_v3.entry_id)
    await hass.async_block_till_done()

    assert config_entry_v3.state is ConfigEntryState.LOADED
    warning = next(r for r in caplog.records if "Skipping feed" in r.message)
    assert warning.levelno == logging.WARNING
    assert "vehicle_types" in warning.message
    assert url in warning.message
    assert _only_example_host(aioclient_mock)


@pytest.mark.parametrize(
    "base_url",
    [
        "http://192.168.1.10",
        "http://gbfs.local",
        "http://localhost:8123",
        "http://[fd00::10]",
        "https://1.1.1.1",
        "https://[2606:4700::1111]",
    ],
)
async def test_feed_on_own_host(
    hass: HomeAssistant, aioclient_mock, base_url: str
) -> None:
    """A feed whose sub-feeds are on its own host works, internal or not."""
    mock_v2_feeds(aioclient_mock, base_url=base_url)
    url = f"{base_url}{DISCOVERY_PATH}"

    result = await _start_flow(hass, url)
    assert result["step_id"] == "stations"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: ["1", "2"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY

    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.station_alpha_bikes_available").state == "9"


async def test_lan_feed_with_other_internal_host(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """A LAN discovery file may list feeds on another LAN host."""
    doc = _feed_urls(
        load_json_fixture("gbfs.json"),
        station_information="http://192.168.1.10/gbfs/en/station_information.json",
        station_status="http://nas.local/gbfs/en/station_status.json",
        system_information="http://192.168.1.10/gbfs/en/system_information.json",
    )
    mock_v2_feeds(
        aioclient_mock, base_url="http://192.168.1.10", overrides={"gbfs": doc}
    )
    mock_v2_feeds(aioclient_mock, base_url="http://nas.local")
    entry = _add_entry(hass, f"http://192.168.1.10{DISCOVERY_PATH}")

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert "http://nas.local/gbfs/en/station_status.json" in _requested(aioclient_mock)


# --- Credentials never reach logs, results or diagnostics ---

SECRET_DISCOVERY_URL = (
    f"https://user:{PASSWORD}@gbfs.example.com/gbfs/3.0/gbfs.json?key={SECRET}"
)
SECRET_FEED_URLS = {
    name: f"{FEED_BASE_V3}/{name}.json?key={SECRET}"
    for name in (
        "system_information",
        "vehicle_types",
        "station_information",
        "station_status",
    )
}


def _secret_discovery() -> dict[str, Any]:
    """The GBFS 3.0 fixture discovery document with a key in every feed URL."""
    return _feed_urls(load_json_fixture("gbfs_v3.json"), **SECRET_FEED_URLS)


def _failure(mode: str, url: str) -> FeedOverride:
    """A failed fetch of url, as aiohttp reports it with the URL in its text."""
    request_info = Mock(real_url=URL(url))
    connection_key = ConnectionKey(
        "gbfs.example.com", 443, True, True, None, None, None
    )
    return {
        "http_500": FeedError(
            exc=aiohttp.ClientResponseError(
                request_info, (), status=500, message="Internal Server Error"
            )
        ),
        "http_500_status": FeedError(500),
        "connection": FeedError(
            exc=aiohttp.ClientConnectorError(connection_key, OSError("refused"))
        ),
        "client_error_with_url": FeedError(exc=aiohttp.ClientError(f"failed {url}")),
        "invalid_url": FeedError(exc=aiohttp.InvalidURL(url)),
        "timeout": FeedError(exc=TimeoutError()),
        "connection_timeout": FeedError(
            exc=aiohttp.ConnectionTimeoutError(f"Connection timeout to host {url}")
        ),
        "invalid_json": FeedText("{not json", "application/json"),
        "wrong_structure": FeedText("[]", "application/json"),
        "too_large": FeedText(json_body(SMALL_FEED_CAP + 1), "application/json"),
    }[mode]


FAILURE_MODES = [
    "http_500",
    "http_500_status",
    "connection",
    "client_error_with_url",
    "invalid_url",
    "timeout",
    "connection_timeout",
    "invalid_json",
    "wrong_structure",
    "too_large",
]

# The error a flow shows for each mode: a failed request can't connect, and a
# body that isn't a usable feed is invalid
FLOW_ERRORS = {
    "http_500": "cannot_connect",
    "http_500_status": "cannot_connect",
    "connection": "cannot_connect",
    "client_error_with_url": "cannot_connect",
    "invalid_url": "cannot_connect",
    "timeout": "cannot_connect",
    "connection_timeout": "cannot_connect",
    "invalid_json": "invalid_feed",
    "wrong_structure": "invalid_feed",
    "too_large": "invalid_feed",
}


def _failing_overrides(feed: str, mode: str) -> dict[str, FeedOverride]:
    """Overrides that make one feed fail while the others stay served."""
    if feed == "gbfs":
        return {"gbfs": _failure(mode, SECRET_DISCOVERY_URL)}
    return {
        "gbfs": _secret_discovery(),
        feed: _failure(mode, SECRET_FEED_URLS[feed]),
    }


# How the translated update errors start; the key alone means they didn't translate
TRANSLATED_ERRORS = (
    "Failed to connect to the feed: ",
    "The feed is not valid GBFS: ",
    "Malformed station_status.json: ",
)


def _assert_no_secrets(text: str) -> None:
    assert PASSWORD not in text
    assert SECRET not in text


# Every message is built in async_fetch_json and the stages only forward it, so each
# failure mode is tested there. The stages below keep one mode per exception type:
# a CannotConnect whose aiohttp text holds the whole URL, so a stage that logged or
# chained the raw error would leak, and an InvalidFeed raised while the parser's
# error is handled.
STAGE_MODES = ["client_error_with_url", "invalid_json"]


@pytest.mark.parametrize("mode", FAILURE_MODES)
async def test_fetch_json_failure_has_no_credentials(
    fetch_session: aiohttp.ClientSession,
    aioclient_mock,
    caplog: pytest.LogCaptureFixture,
    mode: str,
) -> None:
    """Whatever fails, the error names the feed without credentials, unchained."""
    caplog.set_level(logging.DEBUG)
    mock_v3_feeds(
        aioclient_mock,
        overrides={"gbfs": _failure(mode, SECRET_DISCOVERY_URL)},
    )
    # CannotConnect and InvalidFeed are siblings, so this pins the type of each mode
    expected = CannotConnect if FLOW_ERRORS[mode] == "cannot_connect" else InvalidFeed

    with pytest.raises(expected) as err:
        await async_fetch_json(fetch_session, SECRET_DISCOVERY_URL)

    assert sanitize_url(SECRET_DISCOVERY_URL) in str(err.value)
    _assert_no_secrets(str(err.value))
    _assert_no_secrets(repr(err.value))
    # The raw error carries the URL, so it is neither the cause nor visible context
    assert err.value.__cause__ is None
    assert err.value.__suppress_context__ or err.value.__context__ is None
    _assert_no_secrets(caplog.text)


@pytest.mark.parametrize("mode", STAGE_MODES)
@pytest.mark.parametrize("feed", ["gbfs", "station_information", "station_status"])
async def test_setup_failure_logs_no_credentials(
    hass: HomeAssistant,
    aioclient_mock,
    caplog: pytest.LogCaptureFixture,
    feed: str,
    mode: str,
) -> None:
    """A failed setup logs the feed without the userinfo or any query value."""
    caplog.set_level(logging.DEBUG)
    entry = _add_entry(hass, SECRET_DISCOVERY_URL)
    mock_v3_feeds(aioclient_mock, overrides=_failing_overrides(feed, mode))

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert "not ready yet" in caplog.text
    assert "Unexpected error" not in caplog.text
    _assert_no_secrets(caplog.text)
    # The translated retry reason and its placeholder name the feed without them too
    assert entry.reason.startswith(TRANSLATED_ERRORS)
    _assert_no_secrets(entry.reason)
    _assert_no_secrets(repr(entry.error_reason_translation_placeholders))


@pytest.mark.parametrize("mode", STAGE_MODES)
async def test_vehicle_types_failure_logs_no_credentials(
    hass: HomeAssistant,
    aioclient_mock,
    caplog: pytest.LogCaptureFixture,
    mode: str,
) -> None:
    """The e-bike warning names the feed without its credentials."""
    caplog.set_level(logging.DEBUG)
    entry = _add_entry(hass, SECRET_DISCOVERY_URL)
    mock_v3_feeds(
        aioclient_mock,
        overrides={
            "gbfs": _secret_discovery(),
            "vehicle_types": _failure(mode, SECRET_FEED_URLS["vehicle_types"]),
        },
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert "Not counting e-bikes by vehicle type" in caplog.text
    _assert_no_secrets(caplog.text)


@pytest.mark.parametrize("mode", STAGE_MODES)
async def test_poll_failure_logs_no_credentials(
    hass: HomeAssistant,
    aioclient_mock,
    caplog: pytest.LogCaptureFixture,
    mode: str,
) -> None:
    """A failed poll after setup logs and reports the feed without credentials."""
    caplog.set_level(logging.DEBUG)
    entry = _add_entry(hass, SECRET_DISCOVERY_URL)
    mock_v3_feeds(aioclient_mock, overrides={"gbfs": _secret_discovery()})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    aioclient_mock.clear_requests()
    status = _failure(mode, SECRET_FEED_URLS["station_status"])
    mock_v3_feeds(
        aioclient_mock,
        overrides={"gbfs": _secret_discovery(), "station_status": status},
    )
    coordinator = entry.runtime_data
    await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    assert "Error fetching gbfs data" in caplog.text
    _assert_no_secrets(caplog.text)
    _assert_no_secrets(str(coordinator.last_exception))
    _assert_no_secrets(repr(coordinator.last_exception))
    _assert_no_secrets(repr(coordinator.last_exception.translation_placeholders))
    assert str(coordinator.last_exception).startswith(TRANSLATED_ERRORS)


@pytest.mark.parametrize("mode", STAGE_MODES)
@pytest.mark.parametrize("feed", ["gbfs", "station_information"])
async def test_config_flow_failure_has_no_credentials(
    hass: HomeAssistant,
    aioclient_mock,
    caplog: pytest.LogCaptureFixture,
    feed: str,
    mode: str,
) -> None:
    """The flow result and the logs carry no credentials from the typed URL."""
    caplog.set_level(logging.DEBUG)
    mock_v3_feeds(aioclient_mock, overrides=_failing_overrides(feed, mode))

    result = await _start_flow(hass, SECRET_DISCOVERY_URL)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": FLOW_ERRORS[mode]}
    _assert_no_secrets(repr(result))
    _assert_no_secrets(caplog.text)


async def test_options_flow_failure_has_no_credentials(
    hass: HomeAssistant, aioclient_mock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    entry = _add_entry(hass, SECRET_DISCOVERY_URL)
    mock_v3_feeds(
        aioclient_mock,
        overrides={"gbfs": _failure("client_error_with_url", SECRET_DISCOVERY_URL)},
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["reason"] == "cannot_connect"
    _assert_no_secrets(repr(result))
    _assert_no_secrets(caplog.text)


async def test_guard_rejection_has_no_credentials(
    hass: HomeAssistant, aioclient_mock, caplog: pytest.LogCaptureFixture
) -> None:
    """The guard's own messages hide the credentials of the rejected URL."""
    caplog.set_level(logging.DEBUG)
    entry = _add_entry(hass, SECRET_DISCOVERY_URL)
    doc = _feed_urls(
        load_json_fixture("gbfs_v3.json"),
        station_status=f"http://u:{PASSWORD}@127.0.0.1/s.json?key={SECRET}",
        vehicle_types=f"http://u:{PASSWORD}@10.0.0.1/v.json?key={SECRET}",
    )
    mock_v3_feeds(aioclient_mock, overrides={"gbfs": doc})

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert "internal address" in caplog.text
    _assert_no_secrets(caplog.text)

    # The optional feed alone is skipped, with a warning that is clean too
    aioclient_mock.clear_requests()
    caplog.clear()
    doc = _feed_urls(
        load_json_fixture("gbfs_v3.json"),
        vehicle_types=f"http://u:{PASSWORD}@10.0.0.1/v.json?key={SECRET}",
    )
    mock_v3_feeds(aioclient_mock, overrides={"gbfs": doc})
    result = await _start_flow(hass, "https://gbfs.example.com/gbfs/3.0/gbfs.json")
    assert result["step_id"] == "stations"
    assert "Skipping feed vehicle_types" in caplog.text
    _assert_no_secrets(caplog.text)


async def test_diagnostics_redact_url(hass: HomeAssistant, aioclient_mock) -> None:
    """Diagnostics show the feed URL without credentials, and keep the rest."""
    entry = _add_entry(hass, SECRET_DISCOVERY_URL)
    mock_v3_feeds(aioclient_mock, overrides={"gbfs": _secret_discovery()})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["entry"] == {
        "data": {CONF_URL: "https://gbfs.example.com/gbfs/3.0/gbfs.json?key=***"},
        "options": {CONF_STATIONS: ["1", "2"]},
    }
    _assert_no_secrets(json.dumps(diagnostics, default=str))
    assert diagnostics["station_info"]["1"]["name"]
    # The stored entry still holds the real URL: the coordinator needs it
    assert entry.data[CONF_URL] == SECRET_DISCOVERY_URL


async def test_entry_created_with_credentials(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """The typed URL is kept for polling; the unique ID has no userinfo."""
    mock_v3_feeds(aioclient_mock, overrides={"gbfs": _secret_discovery()})

    result = await _start_flow(hass, SECRET_DISCOVERY_URL)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATIONS: ["1"]}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_URL: SECRET_DISCOVERY_URL}
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert PASSWORD not in entry.unique_id
