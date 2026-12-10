"""Tests for the feed size cap and for how a feed body is decoded and parsed."""

from __future__ import annotations

import asyncio
import codecs
import gzip
import math
import time
from typing import Any

import aiohttp
from aiohttp import web
import pytest
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMockResponse

from custom_components.gbfs.const import (
    CONF_STATIONS,
    CONF_URL,
    DOMAIN,
    CannotConnect,
    InvalidFeed,
)
from custom_components.gbfs.coordinator import (
    READ_CHUNK_BYTES,
    TEXT_CODECS,
    _decode_body,
    _parse_text,
    async_fetch_json,
)
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.update_coordinator import UpdateFailed

from .conftest import (
    GBFS_URL,
    SMALL_FEED_CAP,
    FeedText,
    finish_user_flow,
    json_body,
    mock_v2_feeds,
)

PASSWORD = "pa55word"
SECRET = "t0psecret"
TOO_LARGE = f"{GBFS_URL} is larger than 32 MiB"

pytestmark = pytest.mark.usefixtures("small_feed_cap")


async def _fetch(session: aiohttp.ClientSession, url: str = GBFS_URL) -> dict[str, Any]:
    return await async_fetch_json(session, url)


class EndlessStream:
    """A body that never ends, as a hostile feed would send it.

    A fetch that doesn't stop at the cap fails the test here instead of
    exhausting the memory of the test run.
    """

    def __init__(self) -> None:
        self.sent = 0
        self.chunk = 0

    async def iter_chunked(self, size: int):
        self.chunk = size
        while True:
            self.sent += size
            if self.sent > 4 * SMALL_FEED_CAP + READ_CHUNK_BYTES:
                raise AssertionError("the stream was read far past the cap")
            yield b"x" * size


# --- Size cap ---


async def test_content_length_over_cap_is_rejected_unread(
    fetch_session: aiohttp.ClientSession,
    aioclient_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Content-Length over the cap is rejected before the body is read."""
    aioclient_mock.get(
        GBFS_URL, text="{}", headers={"Content-Length": str(SMALL_FEED_CAP + 1)}
    )

    def unread(self):
        pytest.fail("the body was read")

    monkeypatch.setattr(AiohttpClientMockResponse, "content", property(unread))

    with pytest.raises(InvalidFeed) as err:
        await _fetch(fetch_session)
    assert str(err.value) == TOO_LARGE


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Content-Length": "10"},
        {"Content-Length": "not a number"},
        {"Content-Length": ""},
    ],
    ids=["absent", "understated", "unparsable", "empty"],
)
async def test_streamed_body_over_cap_is_rejected(
    fetch_session: aiohttp.ClientSession, aioclient_mock, headers: dict[str, str]
) -> None:
    """Without a usable Content-Length, the bytes read are counted."""
    aioclient_mock.get(GBFS_URL, text=json_body(SMALL_FEED_CAP + 1), headers=headers)

    with pytest.raises(InvalidFeed) as err:
        await _fetch(fetch_session)
    assert str(err.value) == TOO_LARGE


async def test_endless_body_is_cut_at_the_cap(
    fetch_session: aiohttp.ClientSession,
    aioclient_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading stops soon after the cap instead of following the stream."""
    stream = EndlessStream()
    aioclient_mock.get(GBFS_URL, text="{}")
    monkeypatch.setattr(
        AiohttpClientMockResponse, "content", property(lambda self: stream)
    )

    with pytest.raises(InvalidFeed, match="is larger than 32 MiB"):
        await _fetch(fetch_session)
    # The global cap is shrunk for tests, so the chunk size is checked on its own:
    # it bounds how far past the cap a read can go
    assert stream.chunk == READ_CHUNK_BYTES
    assert SMALL_FEED_CAP < stream.sent <= SMALL_FEED_CAP + READ_CHUNK_BYTES


@pytest.mark.parametrize("with_header", [False, True], ids=["streamed", "header"])
async def test_body_exactly_at_the_cap_is_accepted(
    fetch_session: aiohttp.ClientSession, aioclient_mock, with_header: bool
) -> None:
    """The cap is inclusive: its size is allowed, one byte more isn't."""
    headers = {"Content-Length": str(SMALL_FEED_CAP)} if with_header else {}
    aioclient_mock.get(GBFS_URL, text=json_body(SMALL_FEED_CAP), headers=headers)

    data = await _fetch(fetch_session)
    assert len(data["pad"]) > SMALL_FEED_CAP - 20


async def test_oversize_message_has_no_credentials(
    fetch_session: aiohttp.ClientSession, aioclient_mock
) -> None:
    """The message names the feed without the userinfo or any query value."""
    url = f"https://user:{PASSWORD}@gbfs.example.com/gbfs/gbfs.json?key={SECRET}"
    aioclient_mock.get(url, text=json_body(SMALL_FEED_CAP + 1))

    with pytest.raises(InvalidFeed) as err:
        await _fetch(fetch_session, url)
    assert str(err.value) == (
        "https://gbfs.example.com/gbfs/gbfs.json?key=*** is larger than 32 MiB"
    )
    assert PASSWORD not in repr(err.value)
    assert SECRET not in repr(err.value)


@pytest.mark.parametrize("feed", ["gbfs", "station_information", "station_status"])
async def test_setup_retry_when_feed_too_large(
    hass: HomeAssistant,
    aioclient_mock,
    config_entry,
    caplog: pytest.LogCaptureFixture,
    feed: str,
) -> None:
    """An oversized feed is a mapped error, so setup is retried."""
    mock_v2_feeds(
        aioclient_mock,
        overrides={feed: FeedText(json_body(SMALL_FEED_CAP + 1), "application/json")},
    )

    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert "is larger than 32 MiB" in caplog.text
    assert "Unexpected error" not in caplog.text
    assert hass.states.get("sensor.station_alpha_bikes_available") is None


async def test_poll_fails_when_station_status_too_large(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """An oversized poll fails the update; the next good one recovers."""
    mock_v2_feeds(aioclient_mock)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data
    bikes = "sensor.station_alpha_bikes_available"
    assert hass.states.get(bikes).state == "9"

    aioclient_mock.clear_requests()
    mock_v2_feeds(
        aioclient_mock,
        overrides={
            "station_status": FeedText(
                json_body(SMALL_FEED_CAP + 1), "application/json"
            )
        },
    )
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert "is larger than 32 MiB" in str(coordinator.last_exception)
    assert hass.states.get(bikes).state == STATE_UNAVAILABLE
    assert hass.states.get("binary_sensor.station_alpha_renting").state == (
        STATE_UNAVAILABLE
    )

    aioclient_mock.clear_requests()
    mock_v2_feeds(aioclient_mock)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.last_update_success is True
    assert hass.states.get(bikes).state == "9"


async def test_config_flow_shows_invalid_feed_when_feed_too_large(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """The flow reports an oversized feed like any other invalid one."""
    mock_v2_feeds(
        aioclient_mock,
        overrides={
            "station_information": FeedText(
                json_body(SMALL_FEED_CAP + 1), "application/json"
            )
        },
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


async def test_options_flow_aborts_when_feed_too_large(
    hass: HomeAssistant, aioclient_mock, config_entry
) -> None:
    """The options flow aborts with invalid_feed for an oversized feed."""
    mock_v2_feeds(
        aioclient_mock,
        overrides={
            "station_information": FeedText(
                json_body(SMALL_FEED_CAP + 1), "application/json"
            )
        },
    )

    result = await hass.config_entries.options.async_init(config_entry.entry_id)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "invalid_feed"
    assert config_entry.options == {CONF_STATIONS: ["1", "2"]}


# --- Decoding and parsing ---


NAME = "Plaza Peña"


def _named(text: str, encoding: str) -> bytes:
    return f'{{"name": "{text}"}}'.encode(encoding)


@pytest.mark.parametrize(
    ("content", "content_type", "expected"),
    [
        pytest.param(
            _named(NAME, "iso-8859-1"),
            "text/plain; charset=iso-8859-1",
            NAME,
            id="latin1",
        ),
        pytest.param(
            _named("Plaza €", "cp1252"),
            "text/plain; charset=windows-1252",
            "Plaza €",
            id="cp1252",
        ),
        pytest.param(
            _named("東京", "shift_jis"),
            "application/json; charset=shift_jis",
            "東京",
            id="sjis",
        ),
        pytest.param(
            _named(NAME, "utf-16"),
            "application/json; charset=utf-16",
            NAME,
            id="utf16_bom",
        ),
        pytest.param(
            _named("ภาษาไทย", "cp874"),
            "text/plain; charset=windows-874",
            "ภาษาไทย",
            id="cp874",
        ),
        pytest.param(
            _named("香港", "big5hkscs"),
            "text/plain; charset=big5-hkscs",
            "香港",
            id="big5hkscs",
        ),
        pytest.param(_named(NAME, "utf-8"), "text/plain", NAME, id="text_plain_utf8"),
        pytest.param(
            b'\n  {"name": "Plaza Pe\xc3\xb1a"}\r\n ',
            "text/html",
            NAME,
            id="whitespace",
        ),
    ],
)
async def test_declared_charset_is_honored(
    fetch_session: aiohttp.ClientSession,
    aioclient_mock,
    content: bytes,
    content_type: str,
    expected: str,
) -> None:
    """A text charset in the allowlist decodes the body, whatever the content type."""
    aioclient_mock.get(
        GBFS_URL, content=content, headers={"Content-Type": content_type}
    )

    assert await _fetch(fetch_session) == {"name": expected}


WIDE_CHARSETS = ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"]


def _padded(text: str, charset: str) -> bytes:
    """JSON with JSON whitespace on both ends, encoded in a wide charset."""
    return f" \r\n{text}\n\t ".encode(charset)


@pytest.mark.parametrize("charset", WIDE_CHARSETS)
async def test_whitespace_around_wide_text_is_parsed(
    fetch_session: aiohttp.ClientSession, aioclient_mock, charset: str
) -> None:
    """Whitespace is skipped after decoding, so it can't split a code unit.

    Stripping the bytes first removed a single space or newline byte, which broke
    a 2- or 4-byte code unit.
    """
    for text in ('{"name": "Plaza"}', ' {"name": "Plaza"}', '{"name": "Plaza"}\n'):
        aioclient_mock.clear_requests()
        aioclient_mock.get(
            GBFS_URL,
            content=text.encode(charset),
            headers={"Content-Type": f"application/json; charset={charset}"},
        )
        assert await _fetch(fetch_session) == {"name": "Plaza"}

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        GBFS_URL,
        content=_padded('{"name": "Plaza"}', charset),
        headers={"Content-Type": f"application/json; charset={charset}"},
    )
    assert await _fetch(fetch_session) == {"name": "Plaza"}


@pytest.mark.parametrize("padding", ["\x0c", "\x0b"], ids=["form_feed", "vtab"])
async def test_non_json_whitespace_padding_is_invalid_json(
    fetch_session: aiohttp.ClientSession, aioclient_mock, padding: str
) -> None:
    """Form feed and vertical tab are ASCII whitespace but not JSON whitespace.

    The old byte strip removed them; json.loads doesn't skip them.
    """
    aioclient_mock.get(GBFS_URL, content=f'{padding}{{"a": 1}}{padding}'.encode())

    with pytest.raises(InvalidFeed) as err:
        await _fetch(fetch_session)
    assert str(err.value) == f"Invalid JSON in {GBFS_URL}"


@pytest.mark.parametrize(
    ("text", "result"),
    [
        ("", None),
        (" \r\n\t\x0c\x0b", None),
        (' \n{"a": 1}\r\n', {"a": 1}),
        ("[]", []),
    ],
)
def test_parse_text_blank_is_none(text: str, result: Any) -> None:
    """Blank text gives None without parsing, and JSON whitespace is skipped."""
    assert _parse_text(text) == result


@pytest.mark.parametrize("charset", WIDE_CHARSETS)
def test_decode_body_keeps_whitespace(charset: str) -> None:
    """The text is what the bytes say: nothing is stripped before decoding."""
    text = ' {"a": 1}\n'
    assert _decode_body(text.encode(charset), charset) == text
    assert _decode_body(bytearray(text.encode(charset)), charset) == text


@pytest.mark.parametrize(
    "charset",
    [
        "nonsense",
        "base64",
        "idna",
        "unicode_escape",
        "raw_unicode_escape",
        "punycode",
        "utf-7",
        "a\x00b",
    ],
)
async def test_other_charsets_fall_back_to_utf8(
    fetch_session: aiohttp.ClientSession, aioclient_mock, charset: str
) -> None:
    """A charset that isn't allowlisted, or isn't a codec, reads as UTF-8."""
    aioclient_mock.get(
        GBFS_URL,
        content=_named(NAME, "utf-8"),
        headers={"Content-Type": f"application/json; charset={charset}"},
    )

    assert await _fetch(fetch_session) == {"name": NAME}


async def test_punycode_charset_is_not_decoded(
    fetch_session: aiohttp.ClientSession,
    aioclient_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The quadratic punycode decoder can't stall the loop through a header.

    Decoding this body with it takes seconds (about 3 s for 200 kB); the fallback
    to UTF-8 takes milliseconds.
    """
    monkeypatch.setattr("custom_components.gbfs.coordinator.MAX_FEED_BYTES", 10**6)
    aioclient_mock.get(
        GBFS_URL,
        content=b"1" * 200_000,
        headers={"Content-Type": "application/json; charset=punycode"},
    )

    start = time.perf_counter()
    with pytest.raises(InvalidFeed, match="Invalid JSON"):
        await _fetch(fetch_session)
    assert time.perf_counter() - start < 1


def test_non_str_charset_falls_back_to_utf8() -> None:
    """A charset of an unexpected type can't escape as a raw error."""
    assert _decode_body(b'{"a": "\xc3\xb1"}', ("utf-16",)) == '{"a": "ñ"}'  # type: ignore[arg-type]


def test_allowlist_names_are_codecs_lookup_names() -> None:
    """Every name is canonical, so a lookup of a declared charset can match it."""
    assert all(codecs.lookup(name).name == name for name in TEXT_CODECS)


@pytest.mark.parametrize("content", [b"", b"  \r\n\t "], ids=["empty", "blank"])
async def test_empty_body_is_unexpected_response(
    fetch_session: aiohttp.ClientSession, aioclient_mock, content: bytes
) -> None:
    aioclient_mock.get(GBFS_URL, content=content)

    with pytest.raises(InvalidFeed) as err:
        await _fetch(fetch_session)
    assert str(err.value) == f"Unexpected response in {GBFS_URL}"


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"{not json", id="malformed"),
        pytest.param(b'{"a": 1} trailing', id="trailing_data"),
        pytest.param(b'\xef\xbb\xbf{"a": 1}', id="utf8_bom"),
        pytest.param(b'{"a": "\xff"}', id="invalid_utf8"),
        pytest.param(b"[" * 3000, id="unclosed_brackets"),
    ],
)
async def test_undecodable_body_is_invalid_json(
    fetch_session: aiohttp.ClientSession, aioclient_mock, content: bytes
) -> None:
    """Malformed text, a BOM and bad bytes are InvalidFeed, never a raw error."""
    aioclient_mock.get(GBFS_URL, content=content)

    with pytest.raises(InvalidFeed) as err:
        await _fetch(fetch_session)
    assert str(err.value) == f"Invalid JSON in {GBFS_URL}"
    # `from None`: the parser's error, which can quote the body, isn't attached
    assert err.value.__suppress_context__


# stdlib json raises JSONDecodeError for brackets up to a few tens of thousands
# deep and RecursionError beyond that (Python 3.14.10: from about 50,000)
DEEP = b"[" * 200_000


def test_too_deeply_nested_json_raises_recursion_error() -> None:
    """The parser's own limit: the fetch below has to map it."""
    with pytest.raises(RecursionError):
        _parse_text(_decode_body(DEEP, None))


async def test_too_deeply_nested_json_is_invalid_json(
    fetch_session: aiohttp.ClientSession,
    aioclient_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A RecursionError from the parser is InvalidFeed, not a raw error."""
    monkeypatch.setattr("custom_components.gbfs.coordinator.MAX_FEED_BYTES", 10**6)
    aioclient_mock.get(GBFS_URL, content=DEEP)

    with pytest.raises(InvalidFeed) as err:
        await _fetch(fetch_session)
    assert str(err.value) == f"Invalid JSON in {GBFS_URL}"
    assert err.value.__suppress_context__


async def test_nan_and_infinity_parse(
    fetch_session: aiohttp.ClientSession, aioclient_mock
) -> None:
    """The stdlib parser accepts the literals some feeds publish; orjson doesn't.

    Home Assistant's own json() would have refused this feed: parsing with stdlib
    is a deliberate change.
    """
    aioclient_mock.get(GBFS_URL, text='{"a": NaN, "b": Infinity, "c": -Infinity}')

    data = await _fetch(fetch_session)
    assert math.isnan(data["a"])
    assert data["b"] == math.inf
    assert data["c"] == -math.inf


async def test_integer_beyond_64_bits_stays_exact(
    fetch_session: aiohttp.ClientSession, aioclient_mock
) -> None:
    """A huge integer stays an integer, where orjson, Home Assistant's default,
    would read it as a float. Deliberate, like the NaN test above."""
    aioclient_mock.get(GBFS_URL, text=f'{{"n": {2**70}}}')

    data = await _fetch(fetch_session)
    assert data["n"] == 2**70
    assert isinstance(data["n"], int)


# --- Against a real server, where aiohttp does what the mock only imitates ---


@pytest.fixture
async def server(aiohttp_server, socket_enabled):
    """Serve the handlers a test registers, on localhost.

    The only tests that use real sockets, which Home Assistant's test plugin blocks
    unless a test asks (socket_enabled).
    """

    async def start(**routes: Any) -> str:
        app = web.Application()
        for name, handler in routes.items():
            app.router.add_get(f"/{name}", handler)
        started = await aiohttp_server(app)
        return f"http://127.0.0.1:{started.port}"

    return start


async def test_gzip_bomb_is_bounded(server) -> None:
    """A small body on the wire that inflates past the cap is rejected."""
    bomb = gzip.compress(b'{"pad":"' + b"0" * (50 * SMALL_FEED_CAP) + b'"}')
    assert len(bomb) < SMALL_FEED_CAP

    async def handler(request: web.Request) -> web.Response:
        return web.Response(
            body=bomb,
            headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
        )

    base = await server(bomb=handler)
    async with aiohttp.ClientSession() as session:
        with pytest.raises(InvalidFeed, match="is larger than 32 MiB"):
            await async_fetch_json(session, f"{base}/bomb")


async def test_content_length_over_cap_is_rejected_before_the_body(server) -> None:
    """The headers alone decide: a server that never sends the body doesn't hang."""
    release = asyncio.Event()

    async def handler(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(
            headers={"Content-Length": str(10 * SMALL_FEED_CAP)}
        )
        await response.prepare(request)
        await release.wait()
        return response

    base = await server(slow=handler)
    try:
        async with aiohttp.ClientSession() as session:
            async with asyncio.timeout(5):
                with pytest.raises(InvalidFeed, match="is larger than 32 MiB"):
                    await async_fetch_json(session, f"{base}/slow")
    finally:
        release.set()


async def test_endless_stream_is_cut_at_the_cap(server) -> None:
    """A server that never stops sending is cut off once the cap is passed."""
    stopped = asyncio.Event()

    async def handler(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()
        await response.prepare(request)
        try:
            while True:
                await response.write(b"x" * 65536)
        finally:
            stopped.set()

    base = await server(endless=handler)
    async with aiohttp.ClientSession() as session:
        async with asyncio.timeout(5):
            with pytest.raises(InvalidFeed, match="is larger than 32 MiB"):
                await async_fetch_json(session, f"{base}/endless")
            await stopped.wait()


async def test_truncated_body_is_cannot_connect(server) -> None:
    """A body cut short is a ClientPayloadError, which stays a connection error."""

    async def handler(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Length": "1000"})
        await response.prepare(request)
        await response.write(b'{"a":')
        assert request.transport is not None
        request.transport.close()
        return response

    base = await server(cut=handler)
    async with aiohttp.ClientSession() as session:
        with pytest.raises(CannotConnect, match="ClientPayloadError"):
            await async_fetch_json(session, f"{base}/cut")


# Compared with plain aiohttp json(), which parses with stdlib. That is not the
# previous production path: Home Assistant's session response parses with orjson.
PARITY_BODIES = [
    pytest.param(b'{"a": 1}', "application/json", id="json"),
    pytest.param(b'{"a": 1}', "text/plain", id="text_plain"),
    pytest.param(b'{"a": 1}', "", id="no_content_type"),
    pytest.param(b'\n {"a": 1} \n', "application/json", id="whitespace"),
    pytest.param(b"", "application/json", id="empty"),
    pytest.param(b" \n", "text/plain", id="blank"),
    pytest.param(b"[]", "application/json", id="list"),
    pytest.param(b"{nope", "application/json", id="malformed"),
    pytest.param(b'\xef\xbb\xbf{"a": 1}', "application/json", id="bom"),
    pytest.param(
        b'\xef\xbb\xbf{"a": 1}', "application/json; charset=utf-8-sig", id="bom_sig"
    ),
    pytest.param(b'{"a": "\xff"}', "application/json", id="invalid_utf8"),
    pytest.param(
        '{"a": "é"}'.encode("latin-1"),
        "text/plain; charset=iso-8859-1",
        id="latin1",
    ),
    pytest.param('{"a": "é"}'.encode(), "text/plain; charset=nonsense", id="unknown"),
    pytest.param(
        '{"a": "é"}'.encode("utf-16"), "application/json; charset=utf-16", id="utf16"
    ),
    # Intended new behavior: orjson, the previous production parser, refused NaN
    # and read the big integer as a float
    pytest.param(b'{"a": NaN, "b": Infinity}', "application/json", id="nan"),
    pytest.param(f'{{"a": {2**70}}}'.encode(), "application/json", id="big_integer"),
    pytest.param(b'{"a": 1, "a": 2}', "application/json", id="duplicate_key"),
]


@pytest.mark.parametrize(("content", "content_type"), PARITY_BODIES)
async def test_same_result_as_aiohttp_json(
    server, content: bytes, content_type: str
) -> None:
    """The result is what aiohttp's resp.json(content_type=None) gives.

    The decoding is aiohttp's, parsing included, since plain aiohttp uses stdlib.
    """

    async def handler(request: web.Request) -> web.Response:
        headers = {"Content-Type": content_type} if content_type else {}
        return web.Response(body=content, headers=headers)

    base = await server(feed=handler)
    url = f"{base}/feed"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as resp:
            try:
                legacy = await resp.json(content_type=None)
            except ValueError:
                expected, message = None, "Invalid JSON"
            else:
                expected = legacy if isinstance(legacy, dict) else None
                message = "Unexpected response"
        if expected is None:
            with pytest.raises(InvalidFeed, match=message):
                await async_fetch_json(session, url)
        else:
            assert await async_fetch_json(session, url) == expected


@pytest.mark.parametrize("charset", WIDE_CHARSETS)
async def test_padded_wide_text_differs_from_aiohttp_json(server, charset: str) -> None:
    """A documented divergence: aiohttp strips the bytes before it decodes.

    That cuts a code unit of UTF-16 and UTF-32 text padded with whitespace, so
    aiohttp's json() raises where this decoder parses.
    """
    # A leading space breaks the little-endian charsets, a trailing newline the
    # big-endian ones; both ends cover every charset
    body = ' {"a": 1}\n'.encode(charset)

    async def handler(request: web.Request) -> web.Response:
        return web.Response(
            body=body, headers={"Content-Type": f"application/json; charset={charset}"}
        )

    base = await server(feed=handler)
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{base}/feed") as resp:
            with pytest.raises(UnicodeDecodeError):
                await resp.json(content_type=None)
        assert await async_fetch_json(session, f"{base}/feed") == {"a": 1}


async def test_non_text_charset_is_read_as_utf8(server) -> None:
    """A charset aiohttp can't decode with is UTF-8 here; aiohttp's json() raises.

    So there is nothing to compare it with in the parity test above.
    """

    async def handler(request: web.Request) -> web.Response:
        return web.Response(
            body=_named(NAME, "utf-8"),
            headers={"Content-Type": "text/plain; charset=base64"},
        )

    base = await server(feed=handler)
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{base}/feed") as resp:
            with pytest.raises(LookupError):
                await resp.json(content_type=None)
        assert await async_fetch_json(session, f"{base}/feed") == {"name": NAME}
