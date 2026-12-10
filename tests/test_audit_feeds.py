"""Tests for the pure helpers of scripts/audit_feeds.py (no network, no hass)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from scripts import audit_feeds
from scripts.audit_feeds import (
    DEFAULT_WAIT,
    MAX_WAIT,
    _retry_after_seconds,
    audit_system,
    read_catalog,
    read_discovery,
)

URL = "https://example.com/gbfs.json"


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("120", MAX_WAIT),
        ("7", 7),
        ("0", 1),
        ("30", 30),
        ("9999", MAX_WAIT),
        ("²", DEFAULT_WAIT),
        ("12345", DEFAULT_WAIT),
        ("-1", DEFAULT_WAIT),
        ("", DEFAULT_WAIT),
        ("1.5", DEFAULT_WAIT),
        ("9" * 5000, DEFAULT_WAIT),
        ("Wed, 21 Oct 2026 07:28:00 GMT", DEFAULT_WAIT),
    ],
)
def test_retry_after_seconds(header: str, expected: int) -> None:
    """Only 1 to 4 ASCII digits are read; the wait is clamped to 1..MAX_WAIT."""
    assert _retry_after_seconds(header) == expected


class FakeFetcher:
    """Serves one gbfs.json body as the real fetcher does, in a bytearray."""

    def __init__(self, body: bytes, charset: str | None = None) -> None:
        self.body = bytearray(body)
        self.charset = charset

    async def fetch(self, url: str, max_bytes: int = 0) -> tuple[bytearray, str | None]:
        return self.body, self.charset


def _discovery(feeds: list[Any]) -> dict[str, Any]:
    return {"data": {"en": {"feeds": feeds}}}


def _feed(name: str, url: Any = None) -> dict[str, Any]:
    return {
        "name": name,
        "url": f"https://example.com/{name}.json" if url is None else url,
    }


async def _audit(body: bytes, charset: str | None = None) -> audit_feeds.Result:
    return await audit_system(FakeFetcher(body, charset), "sys", URL)


async def test_utf8_bom_is_rejected() -> None:
    """The integration leaves the BOM in the text, so json.loads fails."""
    body = b"\xef\xbb\xbf" + json.dumps(_discovery([])).encode()
    assert json.loads(body) == _discovery([])  # what the audit used to accept
    result = await _audit(body)
    assert result.error is None
    assert result.rejected == ["the integration can't read gbfs.json: invalid JSON"]


@pytest.mark.parametrize("encoding", ["utf-16", "utf-32"])
async def test_undeclared_utf16_or_utf32_is_rejected(encoding: str) -> None:
    body = json.dumps(_discovery([])).encode(encoding)
    result = await _audit(body)
    assert result.error is None
    assert result.rejected == ["the integration can't read gbfs.json: undecodable text"]


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"<html><body>Not found</body></html>", "invalid JSON"),
        (b"", "empty body"),
        (b"\x00\xff garbage", "undecodable text"),
    ],
)
async def test_unreadable_by_both_stays_not_fetched(body: bytes, error: str) -> None:
    result = await _audit(body)
    assert result.error == error
    assert not result.rejected


async def test_declared_utf16_is_accepted() -> None:
    body = json.dumps(_discovery([])).encode("utf-16")
    assert (await _audit(body, "utf-16")).error is None
    assert (await _audit(body)).rejected == [
        "the integration can't read gbfs.json: undecodable text"
    ]


@pytest.mark.parametrize("body", [b"", b"  \n\t "])
async def test_blank_body_is_reported(body: bytes) -> None:
    assert (await _audit(body)).error == "empty body"


async def test_json_list_is_not_an_object() -> None:
    assert (await _audit(b"[]")).error == "not a JSON object"


def test_read_discovery_invalid_json() -> None:
    assert read_discovery(b"{", None) == (None, "invalid JSON")


@pytest.mark.parametrize("bad", [123, None, ["x"], {"a": 1}])
async def test_required_feed_with_other_url_type_is_rejected(bad: Any) -> None:
    """A required feed with a URL that isn't text counts and resolve_feeds rejects it."""
    feeds = [
        _feed("station_information"),
        {"name": "station_status", "url": bad},
    ]
    result = await _audit(json.dumps(_discovery(feeds)).encode())
    assert result.station_based
    assert result.rejected == ["en: The GBFS feed does not publish station_status"]


async def test_missing_required_feed_is_not_station_based() -> None:
    feeds = [_feed("station_information"), _feed("free_bike_status")]
    result = await _audit(json.dumps(_discovery(feeds)).encode())
    assert not result.station_based
    assert not result.rejected


async def test_valid_block_is_station_based() -> None:
    feeds = [_feed("station_information"), _feed("station_status")]
    result = await _audit(json.dumps(_discovery(feeds)).encode())
    assert result.station_based
    assert not result.rejected


async def test_recursion_error_is_invalid_json() -> None:
    assert (await _audit(b"[" * 100_000)).error == "invalid JSON"


async def test_ignored_charset_is_read_as_utf8() -> None:
    """punycode isn't in TEXT_CODECS, so the declared charset is ignored."""
    body = json.dumps(_discovery([])).encode()
    assert (await _audit(body, "punycode")).error is None
    assert not (await _audit(body, "punycode")).rejected


def test_honored_charset_decodes_text() -> None:
    doc = {"data": {"name": "caf\u00e9"}}
    body = json.dumps(doc, ensure_ascii=False).encode("latin-1")
    assert read_discovery(body, "latin-1") == (doc, None)
    assert read_discovery(body, None) == (None, "undecodable text")


async def test_dropped_optional_feed_is_reported() -> None:
    feeds = [
        _feed("station_information"),
        _feed("station_status"),
        _feed("system_information", "http://10.0.0.1/info.json"),
    ]
    result = await _audit(json.dumps(_discovery(feeds)).encode())
    assert result.station_based
    assert result.rejected == []
    assert result.dropped == ["en: system_information http://10.0.0.1/info.json"]


async def test_gbfs_3_feeds_block_is_labelled() -> None:
    feeds = [_feed("station_information"), {"name": "station_status", "url": 5}]
    body = json.dumps({"data": {"feeds": feeds}}).encode()
    result = await _audit(body)
    assert result.station_based
    assert result.rejected == ["3.0: The GBFS feed does not publish station_status"]


@pytest.mark.parametrize("junk", ["x", None, 5, ["a"]])
async def test_non_dict_feed_entries_are_ignored(junk: Any) -> None:
    feeds = [junk, _feed("station_information"), _feed("station_status")]
    result = await _audit(json.dumps(_discovery(feeds)).encode())
    assert result.station_based
    assert not result.rejected


def test_named_ignores_unrelated_feeds_and_junk() -> None:
    feeds = [
        "x",
        None,
        _feed("free_bike_status"),
        _feed("station_status"),
        {"url": "https://example.com/a.json"},
    ]
    assert audit_feeds.named(feeds) == {"station_status"}


async def test_fetch_failure_is_the_error() -> None:
    class Failing:
        async def fetch(self, url: str, max_bytes: int = 0) -> tuple[bytearray, None]:
            raise ValueError("HTTP 404")

    result = await audit_system(Failing(), "sys", URL)
    assert result.error == "HTTP 404"


def test_read_catalog_skips_rows_without_a_url() -> None:
    """A short row or a blank URL is skipped instead of stopping the audit."""
    rows = (
        "System ID,Name,Auto-Discovery URL\n"
        "a,Kept,  https://a.example/gbfs.json \n"
        "b,Short\n"
        "c,Blank,   \n"
    )

    assert read_catalog(rows) == [("a (Kept)", "https://a.example/gbfs.json")]
