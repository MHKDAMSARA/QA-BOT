"""The website check in the hub: for a visitor without a login (public mode), and for you."""

from __future__ import annotations

import re
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from qa import browsercheck, hubauth
from qa.hub import Hub, make_server
from qa.paths import QaPaths
from qa.publiccheck import PublicChecker
from tests.demo_api import DemoApi
from tests.test_hub import Browser, _free_port
from tests.test_publiccheck import _no_browser, _resolver


class Place:
    def __init__(self, tmp_path: Path, public: bool) -> None:
        self.paths = QaPaths(home=(tmp_path / "home").resolve()).ensure()
        self.token = hubauth.new_token(self.paths.home)
        self.checker = PublicChecker(self.paths.home / "public", background=False, resolve=_resolver("93.184.216.34"))
        self.hub = Hub(self.paths, _free_port(), public=public, checker=self.checker, sleep=lambda _s: None)
        self.server = make_server(self.hub)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def browser(self, logged_in: bool = False) -> Browser:
        browser = Browser(self.hub.port)
        if logged_in:
            browser.login(self.token)
        return browser

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def public(tmp_path: Path) -> Iterator[Place]:
    place = Place(tmp_path, public=True)
    yield place
    place.stop()


@pytest.fixture
def private(tmp_path: Path) -> Iterator[Place]:
    place = Place(tmp_path, public=False)
    yield place
    place.stop()


def _start(browser: Browser, url: str, **fields: str) -> tuple[int, dict[str, str], str]:
    return browser.post("/check", {"url": url, "device-desktop": "on", "device-phone": "on", **fields})


def test_a_visitor_sees_the_check_page_and_nothing_else(public: Place) -> None:
    visitor = public.browser()
    status, _headers, text = visitor.get("/")
    assert status == 200 and "Check the site" in text and "What is never done" in text and 'action="/check"' in text
    assert 'name="csrf"' not in text  # a visitor form carries no secret
    for path in ("/dashboard", "/runs", "/review", "/status", "/new"):
        assert visitor.get(path)[1]["location"] == "/login", path


def test_a_visitor_check_from_start_to_report(public: Place, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_browser(monkeypatch)
    site = DemoApi()
    try:
        site.route("GET", "/", body=b"<html><head><title>Shop</title></head><body>hi</body></html>", headers={"Content-Type": "text/html"})
        visitor = public.browser()
        # A visitor may not check this machine: the address check is strict.
        status, _headers, text = _start(visitor, site.url)
        assert status == 400 and "Only https addresses" in text
        status, headers, _text = _start(visitor, "https://shop.example")
        assert status == 303 and re.fullmatch(r"/r/[A-Za-z0-9_-]{20,40}", headers["location"])
        report_url = headers["location"]
        status, _headers, text = visitor.get(report_url)
        assert status == 200 and 'http-equiv="refresh"' in text and "waits for its turn" in text
        # Run the waiting check here (in the hub, a background thread does this), against the local demo site.
        report_id = report_url.rsplit("/", 1)[1]
        report = public.checker.get(report_id)
        assert report is not None
        report.url, report.strict = site.url, False
        public.checker._save(report)
        public.checker.run(report_id)
        status, _headers, text = visitor.get(report_url)
        assert status == 200 and "Audit report" in text and 'http-equiv="refresh"' not in text
        assert "How to fix it:" in text and "Send a Content-Security-Policy header" in text
        assert f'src="/r/{report_id}/phone.png"' in text
        status, headers, image = visitor._send("GET", f"/r/{report_id}/phone.png", None, {})
        assert status == 200 and headers["content-type"] == "image/png"
        status, headers, download = visitor.get(f"{report_url}/report.html")
        assert status == 200 and "attachment" in headers["content-disposition"]
        assert "<style>" in download and "data:image/png;base64," in download
        assert visitor.get("/r/" + "x" * 30)[0] == 404 and visitor.get("/r/../hub.json")[0] == 404
    finally:
        site.stop()


def test_the_limits_of_a_visitor_and_the_origin(public: Place) -> None:
    visitor = public.browser()
    for _ in range(3):
        assert _start(visitor, "https://shop.example")[0] == 303
    status, _headers, text = _start(visitor, "https://shop.example")
    assert status == 400 and "3 checks per hour" in text
    # A form on another site cannot start a check.
    other = public.browser()
    assert other.post("/check", {"url": "https://shop.example"}, Origin="https://evil.example")[0] == 403


def test_without_public_mode_only_you_can_check(private: Place, monkeypatch: pytest.MonkeyPatch) -> None:
    visitor = private.browser()
    assert visitor.get("/")[1]["location"] == "/login"
    assert _start(visitor, "https://shop.example")[0] == 403
    you = private.browser(logged_in=True)
    text = you.get("/new")[2]
    assert "Check the site" in text and 'name="csrf"' in text and 'href="/new" class="nav on"' in text
    token = you.csrf("/new")
    # Your own check may take this machine (a test copy), and has no limit per hour.
    status, headers, _text = _start(you, "http://127.0.0.1:8787", csrf=token)
    assert status == 303 and headers["location"].startswith("/r/")
    assert you.get(headers["location"])[0] == 200
    assert private.browser().get(headers["location"])[1]["location"] == "/login"  # a report needs the login here


def test_the_page_is_safe_for_text_of_a_site(public: Place, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(*_args: Any, **_kw: Any) -> Any:
        return browsercheck.BrowserResult()

    monkeypatch.setattr(browsercheck, "check_pages", fake)
    site = DemoApi()
    try:
        evil = b'<html><head><title>x</title></head><body><a href="/<script>alert(1)</script>">x</a></body></html>'
        site.route("GET", "/", body=evil, headers={"Content-Type": "text/html"})
        visitor = public.browser()
        report_url = _start(visitor, "https://shop.example")[1]["location"]
        report_id = report_url.rsplit("/", 1)[1]
        report = public.checker.get(report_id)
        assert report is not None
        report.url, report.strict = site.url, False
        public.checker._save(report)
        public.checker.run(report_id)
        text = visitor.get(report_url)[2]
        assert "<script>alert(1)</script>" not in text and "&lt;script&gt;" in text
    finally:
        site.stop()
