"""Tests for the website check. A small demo site on 127.0.0.1 is the site."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from qa.models import ProofLevel, SandboxLevel, Severity, WebConfig
from qa.webcheck import run_web_stage, same_site_path
from tests.demo_api import DemoApi

HTML = {"Content-Type": "text/html; charset=utf-8"}
SAFE = {
    **HTML,
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


@pytest.fixture
def site() -> Iterator[DemoApi]:
    server = DemoApi()
    yield server
    server.stop()


def _run(site: DemoApi, tmp_path: Path, limits: str = "", **config: Any) -> Any:
    scope = tmp_path / "scope.toml"
    scope.write_text(
        f'environment = "test"\n[[target]]\nbase_url = "{site.url}"\n[limits]\nrequests_per_second = 100\n{limits}', encoding="utf-8"
    )
    # The walk of the pages only. The browser and the private files have their own tests below.
    config = {"browser": False, "private_files": False, **config}
    return run_web_stage(WebConfig(enabled=True, **config), scope, tmp_path, tmp_path, SandboxLevel.NONE, {})


def test_links_stay_on_the_site() -> None:
    assert same_site_path("/about", "/") == "/about"
    assert same_site_path("team?x=1#top", "/about/us") == "/about/team"
    assert same_site_path("../shop", "/a/b/c") == "/a/shop"
    for link in ("https://evil.example/x", "//evil.example/x", "mailto:a@b.c", "javascript:alert(1)", "tel:123", "\\\\evil"):
        assert same_site_path(link, "/") is None, link


def test_the_walk_finds_broken_pages_and_never_leaves_the_site(site: DemoApi, tmp_path: Path) -> None:
    other = DemoApi()
    try:
        page = f'<a href="/about">About</a> <a href="/gone">Old</a> <a href="{other.url}/x">Other site</a> <a href="/crash">x</a>'
        site.route("GET", "/", body=page.encode(), headers=SAFE)
        site.route("GET", "/about", body=b'<a href="/">home</a>', headers=SAFE)
        site.route("GET", "/crash", 500, body=b"boom", headers=HTML)
        site.route("GET", "/old", 302, headers={"Location": other.url + "/login"})
        stage = _run(site, tmp_path, pages=["/", "/old"])
        assert other.requests == []  # no link and no redirect to another site was followed
    finally:
        other.stop()
    found = {finding.path: finding for finding in stage.findings}
    assert set(found) == {"GET /gone", "GET /crash"} and not stage.incomplete and stage.not_tested == []
    gone, crash = found["GET /gone"], found["GET /crash"]
    assert gone.rule_id == "web.broken-page" and gone.severity is Severity.MEDIUM and gone.proof_level is ProofLevel.REPRODUCED
    assert gone.message == "The page /gone answered with status 404. The page / links to it. It was the same in 2 of 2 more tries."
    assert crash.severity is Severity.HIGH and crash.snippet == "GET /crash\nanswer: status 500"
    assert stage.detail["pages"] == 5 and all(seen.method == "GET" for seen in site.requests)


def test_missing_safety_headers_and_a_weak_cookie_are_reported_once(site: DemoApi, tmp_path: Path) -> None:
    site.route("GET", "/", body=b'<a href="/b">b</a>', headers={**HTML, "Set-Cookie": "session=abc123; Path=/"})
    site.route("GET", "/b", body=b"<p>b</p>", headers=HTML)
    site.route("GET", "/data.json", json_body={"a": 1})
    stage = _run(site, tmp_path, pages=["/", "/data.json"])
    rules = sorted((finding.rule_id, finding.message.split(" (")[0]) for finding in stage.findings)
    assert rules == [
        ("web.cookie", "The cookie session"),
        ("web.missing-header", "The site does not send the header content-security-policy"),
        ("web.missing-header", "The site does not send the header referrer-policy"),
        ("web.missing-header", "The site does not send the header x-content-type-options"),
        ("web.missing-header", "The site does not send the header x-frame-options"),
    ]  # once for the site, not once per page, and nothing for the JSON file
    assert all(finding.proof_level is ProofLevel.TOOL_REPORTED for finding in stage.findings)
    assert "abc123" not in "".join(f"{f.message}{f.snippet}" for f in stage.findings)  # the value of a cookie is never kept
    cookie = next(f for f in stage.findings if f.rule_id == "web.cookie")
    assert "has no HttpOnly and no SameSite" in cookie.message
    # The same problems have the same IDs in the next run.
    assert {f.fingerprint for f in _run(site, tmp_path, pages=["/", "/data.json"]).findings} == {f.fingerprint for f in stage.findings}


def test_the_limits_hold_and_a_site_that_is_down_is_said(site: DemoApi, tmp_path: Path) -> None:
    links = "".join(f'<a href="/p{number}">p</a>' for number in range(10))
    site.route("GET", "/", body=links.encode(), headers=SAFE)
    stage = _run(site, tmp_path, max_pages=3)
    assert stage.detail["pages"] == 3
    assert stage.not_tested[0].reason == "3 page(s) were checked. 8 more were found but not asked: the limit is 3."
    stage = _run(site, tmp_path, limits="max_requests = 2\n")
    assert stage.incomplete and "The limit of 2 requests" in stage.not_tested[0].reason and len(site.requests) <= 9 + 2
    site.stop()
    stage = _run(site, tmp_path)
    assert stage.incomplete and stage.findings == []
    assert stage.not_tested[0].reason == "The site does not accept connections."
    missing = run_web_stage(WebConfig(enabled=True), tmp_path / "none.toml", tmp_path, tmp_path, SandboxLevel.NONE, {})
    assert missing.incomplete and "There is no scope file" in missing.not_tested[0].reason


def test_private_files_are_found_and_their_content_is_never_kept(site: DemoApi, tmp_path: Path) -> None:
    site.route("GET", "/", body=b"<p>home</p>", headers=SAFE)
    site.route("GET", "/.env", body=b"DB_PASSWORD=hunter2-very-secret\n", headers={"Content-Type": "text/plain"})
    # A site that answers every address with its start page has no .git: that is not a finding.
    site.route("GET", "/.git/config", body=b"<!doctype html><html>[core] home</html>", headers=HTML)
    stage = _run(site, tmp_path, private_files=True)
    (found,) = [finding for finding in stage.findings if finding.rule_id == "web.public-file"]
    assert found.path == "GET /.env" and found.severity is Severity.CRITICAL and found.proof_level is ProofLevel.REPRODUCED
    assert "hunter2" not in f"{found.message}{found.snippet}"


def test_the_browser_part_runs_in_the_stage(site: DemoApi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from qa import browsercheck

    calls: list[tuple[str, list[str], list[str]]] = []

    def fake(base: str, host: str, port: int, address: str, paths: Any, devices: Any, folder: Path, **_kw: Any) -> Any:
        calls.append((base, list(paths), list(devices)))
        result = browsercheck.BrowserResult(texts={"/": "welcome to the shop"}, pages=1)
        result.findings = browsercheck.page_findings("/", browsercheck.read_page("<p>x</p>"), False, True)
        return result

    monkeypatch.setattr(browsercheck, "check_pages", fake)
    site.route("GET", "/", body=b"<p>home</p>", headers=SAFE)
    stage = _run(site, tmp_path, browser=True, devices=["phone"], expect=["shop", "Opening hours"])
    assert calls == [(f"http://127.0.0.1:{site.port}", ["/"], ["phone"])]
    rules = sorted(finding.rule_id for finding in stage.findings)
    assert rules == ["web.missing-text", "web.no-title", "web.no-viewport"]
    assert next(f for f in stage.findings if f.rule_id == "web.missing-text").message == 'No checked page shows "Opening hours".'
