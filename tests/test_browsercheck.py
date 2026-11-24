"""Tests for the browser part: what is read from a page, the lock of the browser, and one real browser start."""

from __future__ import annotations

import socket
from collections.abc import Iterator
from pathlib import Path

import pytest

from qa import browsercheck as b
from qa import devtools
from qa.models import Severity
from qa.fixes import fix_for
from tests.demo_api import DemoApi

PAGE = (
    "<html><head><title> My   shop </title></head><body>"
    '<img src="/a.png"><img src="/b.png" alt="">'
    '<label for="mail">Mail</label><input id="mail" type="email">'
    '<input type="text" name="q"><input type="hidden" name="t"><input aria-label="Search">'
    '<label>Name <input name="n"></label>'
    '<input type="password" name="p"><form action="http://example.org/login"></form>'
    '<script src="http://cdn.example.org/x.js"></script><script>var s = "not text";</script>'
    "<p>Prices and   Contact</p></body></html>"
)


def test_what_is_read_from_a_page() -> None:
    facts = b.read_page(PAGE)
    assert facts.title == "My shop" and not facts.viewport
    assert facts.images_without_alt == 1  # alt="" is fine: a picture that is only decoration
    assert facts.fields_without_label == 2  # the search field "q" and the password field
    assert facts.password_fields == 1 and facts.insecure_forms == 1
    assert facts.insecure_files == ["http://cdn.example.org/x.js"]
    assert "prices and contact" in facts.text and "not text" not in facts.text


def test_problems_of_a_page_each_with_a_fix() -> None:
    found = b.page_findings("/", b.read_page(PAGE), https=True, local=False)
    rules = sorted(finding.rule_id for finding in found)
    assert rules == ["web.form-label", "web.image-alt", "web.mixed-content", "web.no-viewport", "web.password-http"]
    assert all(fix_for(finding) is not None for finding in found)
    good = '<html><head><title>T</title><meta name="viewport" content="width=device-width"></head><body></body></html>'
    assert b.page_findings("/", b.read_page(good), https=True, local=False) == []
    # A password over plain http on this machine (a test copy) is not reported.
    password = good + '<input type="password" aria-label="Password">'
    assert b.page_findings("/", b.read_page(password), https=False, local=True) == []
    assert [f.rule_id for f in b.page_findings("/", b.read_page(password), https=False, local=False)] == [
        "web.password-http"
    ]


def test_missing_words_are_found() -> None:
    found = b.missing_texts(["Contact", "opening hours", " "], {"/": "prices and contact", "/a": "about us"})
    assert [finding.message for finding in found] == ['No checked page shows "opening hours".']


def test_the_browser_is_locked_to_one_site() -> None:
    args = b.browser_args("edge", "shop.example.org", 443, "203.0.113.7")
    assert args[0] == "edge" and "--headless=new" in args
    assert "--proxy-server=http://127.0.0.1:9" in args
    assert "--proxy-bypass-list=<-loopback>;shop.example.org:443" in args  # "<-loopback>" first: the order matters
    assert "--host-resolver-rules=MAP shop.example.org 203.0.113.7" in args
    assert not any(arg.startswith("--host-resolver") for arg in b.browser_args("edge", "127.0.0.1", 80, "127.0.0.1"))
    assert not any("remote-allow-origins" in arg for arg in args)  # no web page may talk to the debugging port


def _visit(device: str = "desktop", **values: object) -> devtools.Visit:
    width = b.DEVICES[device][0]
    found: dict[str, object] = {"page_width": width, "screen_width": width, **values}
    return devtools.Visit(url="http://x/", device=device, loaded=True, **found)  # type: ignore[arg-type]


def test_what_a_visit_turns_into() -> None:
    good = '<html><head><title>T</title><meta name="viewport" content="width=device-width"></head><body></body></html>'
    assert b.visit_findings("/", [_visit(html=good), _visit("phone")], https=True, local=False) == []
    visits = [
        _visit(html=good, script_errors=["TypeError: x is null", "TypeError: x is null"], failed_files=["/a.png (status 404)"], load_ms=7200),
        _visit("phone", page_width=900, script_errors=["ReferenceError: y"]),
    ]
    found = {finding.rule_id: finding for finding in b.visit_findings("/shop", visits, https=True, local=False)}
    assert set(found) == {"web.script-error", "web.failed-file", "web.too-wide", "web.slow-load"}
    assert found["web.script-error"].message == "The page /shop has 2 script error(s), for example: TypeError: x is null."
    assert found["web.script-error"].severity is Severity.MEDIUM
    assert found["web.too-wide"].message == "At phone size (390 px) the page /shop is 900 px wide, so users must scroll sideways."
    assert found["web.slow-load"].message == "The page /shop needed 7.2 seconds to load in the browser."
    assert all(fix_for(finding) is not None for finding in found.values())
    # When files of other sites were not loaded, a script error may come from that: it is said, and the problem is small.
    blocked = b.visit_findings("/", [_visit(html=good, script_errors=["Error"], other_sites=["https://cdn.example/x.js"])], https=True, local=False)
    assert blocked[0].severity is Severity.LOW and "can come from that" in blocked[0].message
    # A page that the browser could not open gives no finding here: the walk of the pages reports it.
    assert b.visit_findings("/", [devtools.Visit(url="x", device="desktop", error="net::ERR_FAILED")], https=True, local=False) == []


def test_the_websocket_frames() -> None:
    left, right = socket.socketpair()
    try:
        client = devtools.WebSocket(left)
        client.send("hello é")
        raw = right.recv(1024)
        assert raw[0] == 0x81 and raw[1] & 0x80  # a text frame, masked as a client must
        size, key = raw[1] & 0x7F, raw[2:6]
        assert devtools._mask(raw[6 : 6 + size], key).decode("utf-8") == "hello é"
        big = ("x" * 70000).encode()
        right.sendall(bytes([0x01, 127]) + len(big[:40000]).to_bytes(8, "big") + big[:40000])  # first piece of a message
        right.sendall(bytes([0x89, 2]) + b"hi")  # a ping in between
        right.sendall(bytes([0x80, 126]) + (30000).to_bytes(2, "big") + big[40000:])  # the last piece
        assert client.recv() == "x" * 70000
        pong = right.recv(1024)
        assert pong[0] == 0x8A  # the ping got its answer
        right.sendall(bytes([0x88, 0]))
        with pytest.raises(devtools.BrowserError, match="closed"):
            client.recv()
    finally:
        left.close()
        right.close()


def test_a_timeout_in_the_middle_of_a_frame_loses_nothing() -> None:
    left, right = socket.socketpair()
    try:
        client = devtools.WebSocket(left)
        frame = bytes([0x81, 5]) + b"hello"
        right.sendall(frame[:4])
        left.settimeout(0.2)
        with pytest.raises((TimeoutError, socket.timeout)):
            client.recv()
        right.sendall(frame[4:])
        assert client.recv() == "hello"
    finally:
        left.close()
        right.close()


def test_without_a_browser_the_part_is_skipped_and_said(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(b, "find_browser", lambda: None)
    result = b.check_pages("http://127.0.0.1:1", "127.0.0.1", 1, "127.0.0.1", ["/"], ["desktop"], tmp_path, https=False, local=True)
    assert result.pages == 0 and "No browser" in result.not_tested[0].reason


@pytest.fixture
def two_sites() -> Iterator[tuple[DemoApi, DemoApi]]:
    site, other = DemoApi(), DemoApi()
    yield site, other
    site.stop()
    other.stop()


@pytest.mark.skipif(b.find_browser() is None, reason="no Edge, Chrome or Chromium on this machine")
def test_a_real_browser_finds_the_problems_and_reaches_nothing_else(two_sites: tuple[DemoApi, DemoApi], tmp_path: Path) -> None:
    site, other = two_sites
    page = (
        '<html><head><title>Shop</title><meta name="viewport" content="width=device-width, initial-scale=1"></head><body>'
        "<div id='x'></div><div style='width:900px'>a wide box</div><img src='/missing.png' alt='m'>"
        "<script>document.getElementById('x').textContent = 'Built by a script';</script>"
        "<script>notThere();</script>"
        f"<img src='http://localhost:{other.port}/track.png' alt='t'><img src='http://127.0.0.1:{other.port}/t2.png' alt='t'>"
        "</body></html>"
    )
    site.route("GET", "/", body=page.encode(), headers={"Content-Type": "text/html"})
    result = b.check_pages(site.url, "127.0.0.1", site.port, "127.0.0.1", ["/"], ["desktop", "phone"], tmp_path, https=False, local=True)
    assert result.pages == 1 and "built by a script" in result.texts["/"]
    assert [device for device, _path in result.pictures] == ["desktop", "phone"] and (tmp_path / "phone.png").stat().st_size > 1000
    found = {finding.rule_id: finding.message for finding in result.findings}
    assert "notThere is not defined" in found["web.script-error"]
    assert "/missing.png (status 404)" in found["web.failed-file"] and "favicon" not in found["web.failed-file"]
    assert found["web.too-wide"].startswith("At phone size (390 px) the page / is ")
    assert other.requests == []  # other ports of this machine were never reached
    assert any("2 file(s) from other sites" in note.reason for note in result.not_tested)
