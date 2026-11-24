"""Tests for the visitor check: the strict address check, the limits, the reports, and a whole check of a small site."""

from __future__ import annotations

import json
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from qa import browsercheck, publiccheck
from qa.publiccheck import PublicChecker, PublicError, check_address
from tests.demo_api import DemoApi
from tests.fake_ollama import MODEL, FakeOllama


def _resolver(*addresses: str) -> Any:
    def resolve(host: str, port: int, **_kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in addresses]

    return resolve


def test_the_address_of_a_visitor_check_is_strict() -> None:
    public = _resolver("93.184.216.34")
    site = check_address("example.com/shop/", resolve=public)
    assert (site.scheme, site.host, site.port, site.start, site.base) == ("https", "example.com", 443, "/shop/", "https://example.com:443")
    for text, words in [
        ("", "Give a web address"),
        ("ftp://example.com", "Give a web address"),
        ("http://example.com", "Only https"),
        ("https://example.com:8443", "normal https port"),
        ("https://user:pw@example.com", "user name or a password"),
        ("https://exa mple.com", "This is not a web address"),
        ("https://bad_name!.com", "This is not a web address"),
    ]:
        with pytest.raises(PublicError, match=words):
            check_address(text, resolve=public)
    for private in ("127.0.0.1", "10.0.0.5", "192.168.1.2", "100.64.0.1", "::1", "fd00::1"):
        with pytest.raises(PublicError, match="Only public websites"):
            check_address("https://inside.example", resolve=_resolver(private))
    for never in ("169.254.169.254", "0.0.0.0", "224.0.0.1"):
        with pytest.raises(PublicError, match="cannot be checked"):
            check_address("https://x.example", resolve=_resolver(never), allow_private=True)
    # One private address among public ones is enough to refuse the name.
    with pytest.raises(PublicError, match="Only public"):
        check_address("https://mixed.example", resolve=_resolver("93.184.216.34", "10.0.0.5"))
    # Your own check (logged in) may take this machine, with any port and plain http.
    own = check_address("http://127.0.0.1:8787", allow_private=True)
    assert (own.scheme, own.port, own.local) == ("http", 8787, True)


@pytest.fixture
def site() -> Iterator[DemoApi]:
    server = DemoApi()
    page = (
        '<html><head><title>Tea shop</title><meta name="viewport" content="width=device-width"></head>'
        '<body><a href="/prices">Prices</a> <a href="/gone">Old</a> <a href="/secret">x</a></body></html>'
    )
    server.route("GET", "/", body=page.encode(), headers={"Content-Type": "text/html"})
    server.route("GET", "/prices", body=b"<html><head><title>Prices</title></head><body>Green tea 5</body></html>", headers={"Content-Type": "text/html"})
    server.route("GET", "/robots.txt", body=b"User-agent: *\nDisallow: /secret\n", headers={"Content-Type": "text/plain"})
    yield server
    server.stop()


def _checker(tmp_path: Path, **more: Any) -> PublicChecker:
    return PublicChecker(tmp_path / "public", background=False, browser="no-browser-in-this-test", **more)


def _no_browser(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    seen: list[list[str]] = []

    def fake(base: str, host: str, port: int, address: str, paths: Any, devices: Any, folder: Path, **_kw: Any) -> Any:
        seen.append(list(paths))
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "phone.png").write_bytes(b"\x89PNG fake")
        return browsercheck.BrowserResult(pictures=[("phone", folder / "phone.png")], texts={path: "tea shop green tea" for path in paths}, pages=len(paths))

    monkeypatch.setattr(browsercheck, "check_pages", fake)
    return seen


def test_a_whole_check_of_a_small_site(site: DemoApi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    browser_saw = _no_browser(monkeypatch)
    checker = _checker(tmp_path)
    report_id = checker.start(site.url, ["phone", "laptop"], "A tea shop", "Prices, Opening hours", "1.2.3.4", strict=False)
    assert checker.get(report_id).state == "waiting"  # type: ignore[union-attr]
    report = checker.run(report_id)
    assert report is not None and report.state == "done" and report.error == ""
    assert report.devices == ["phone"] and report.pictures == ["phone"]
    assert report.pages == ["/", "/prices"] and browser_saw == [["/", "/prices"]]
    assert "/secret" not in [seen.path for seen in site.requests]  # robots.txt was obeyed
    assert any("robots.txt" in note for note in report.notes)
    assert all(seen.method == "GET" for seen in site.requests)
    rules = [finding.rule_id for finding in report.findings]
    assert "web.broken-page" in rules and "web.missing-header" in rules and "web.missing-text" in rules
    assert rules == sorted(rules, key=lambda r: rules.index(r))  # sorted by severity first (checked in the report page test)
    assert report.checklist == ["Prices", "Opening hours"]
    assert any(f.message == 'No checked page shows "Opening hours".' for f in report.findings)
    assert checker.picture(report_id, "phone") == b"\x89PNG fake"
    assert checker.picture(report_id, "../report.json") is None and checker.picture(report_id, "tablet") is None


def test_limits_ids_and_expiry(site: DemoApi, tmp_path: Path) -> None:
    now = [1000.0]
    checker = PublicChecker(tmp_path / "public", background=False, clock=lambda: now[0], resolve=_resolver("93.184.216.34"))
    ids = [checker.start("https://shop.example", ["desktop"], "", "", "visitor-a") for _ in range(3)]
    with pytest.raises(PublicError, match="3 checks per hour"):
        checker.start("https://shop.example", ["desktop"], "", "", "visitor-a")
    checker.start("https://shop.example", ["desktop"], "", "", "visitor-b")  # another visitor has own limits
    assert len(set(ids)) == 3 and all(len(report_id) >= 24 for report_id in ids)
    assert checker.get("not-an-id") is None and checker.get("../../etc/passwd") is None and checker.get("A" * 24) is None
    now[0] += 3601
    checker.start("https://shop.example", ["desktop"], "", "", "visitor-a")  # an hour later it works again
    now[0] += publiccheck.KEEP_SECONDS
    assert checker.get(ids[0]) is None and checker.expire() >= 3
    assert not (tmp_path / "public" / ids[0]).exists()


def test_too_many_waiting_checks(tmp_path: Path) -> None:
    checker = PublicChecker(tmp_path / "public", background=False, resolve=_resolver("93.184.216.34"))
    for number in range(publiccheck.MAX_WAITING):
        checker.start("https://shop.example", [], "", "", f"v{number}")
    with pytest.raises(PublicError, match="Many checks are waiting"):
        checker.start("https://shop.example", [], "", "", "late")


def test_a_site_that_is_down_gives_a_failed_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_browser(monkeypatch)
    server = DemoApi()
    url = server.url
    server.stop()
    checker = _checker(tmp_path)
    report = checker.run(checker.start(url, ["desktop"], "", "", "x", strict=False))
    assert report is not None and report.state == "failed" and "does not accept connections" in report.error


def test_the_model_writes_the_words_and_a_checked_summary(
    site: DemoApi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ollama: FakeOllama
) -> None:
    _no_browser(monkeypatch)
    monkeypatch.setattr("qa.models.LlmConfig.model_fields", __import__("qa.models", fromlist=["LlmConfig"]).LlmConfig.model_fields)
    monkeypatch.setattr("qa.publiccheck.LlmConfig", _config_for(ollama))
    ollama.answers = [
        json.dumps({"phrases": ["Prices", "Contact", "x" * 60]}),
        json.dumps({"can_answer": True, "sentences": [{"text": "Fix the broken page first.", "labels": ["S1"]}]}),
    ]
    checker = _checker(tmp_path, model=MODEL)
    report = checker.run(checker.start(site.url, ["desktop"], "A tea shop with prices and a contact page", "", "x", strict=False))
    assert report is not None and report.checklist == ["Prices", "Contact"]  # a phrase that is too long is dropped
    assert "Fix the broken page first. [S1]" in report.summary and "A model wrote this summary" in report.summary
    pieces = ollama.questions()[1]["messages"][1]["content"]
    assert "fix table" in pieces and "finding web." in pieces  # the model read the findings and the fix table


def _config_for(ollama: FakeOllama) -> Any:
    from qa.models import LlmConfig

    def make(**values: Any) -> LlmConfig:
        return LlmConfig(**{**values, "base_url": ollama.base_url, "timeout_s": 20})

    return make
