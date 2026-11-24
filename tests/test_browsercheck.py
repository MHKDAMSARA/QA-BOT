"""Tests for the browser part: what is read from a page, the lock of the browser, and one real browser start."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from qa import browsercheck as b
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


def test_the_browser_is_locked_to_one_site(tmp_path: Path) -> None:
    args = b.browser_args("edge", "shop.example.org", 443, "203.0.113.7", tmp_path, (390, 844))
    assert "--proxy-server=http://127.0.0.1:9" in args
    assert "--proxy-bypass-list=<-loopback>;shop.example.org:443" in args  # "<-loopback>" first: the order matters
    assert "--host-resolver-rules=MAP shop.example.org 203.0.113.7" in args
    assert f"--user-data-dir={tmp_path}" in args and "--window-size=390,844" in args
    assert not any(arg.startswith("--host-resolver") for arg in b.browser_args("edge", "127.0.0.1", 80, "127.0.0.1", tmp_path, (1, 1)))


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
def test_a_real_browser_sees_script_text_and_reaches_nothing_else(two_sites: tuple[DemoApi, DemoApi], tmp_path: Path) -> None:
    site, other = two_sites
    page = (
        "<html><head><title>Shop</title></head><body><div id='x'></div>"
        "<script>document.getElementById('x').textContent = 'Built by a script';</script>"
        f"<img src='http://localhost:{other.port}/track.png'><img src='http://127.0.0.1:{other.port}/t2.png'></body></html>"
    )
    site.route("GET", "/", body=page.encode(), headers={"Content-Type": "text/html"})
    result = b.check_pages(site.url, "127.0.0.1", site.port, "127.0.0.1", ["/"], ["phone"], tmp_path, https=False, local=True)
    assert result.pages == 1 and "built by a script" in result.texts["/"]
    assert [device for device, _path in result.pictures] == ["phone"] and (tmp_path / "phone.png").stat().st_size > 1000
    assert other.requests == []  # another port of this machine was never reached
    assert any(seen.path == "/" for seen in site.requests)
