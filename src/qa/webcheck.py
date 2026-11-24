"""The website check: walk the pages of your own site and look for problems.

No model and no browser is used. The tool asks for a page, reads the
links to other pages of the same site, and goes on until it has seen
every page or reached its limit.

What it reports:

* a page that answers with an error (also: which page links to it),
* a page that gives no answer in time, or is slow,
* safety headers that the site does not send (they tell the browser to
  block some attacks),
* a cookie that a script can read, or that is not tied to the site.

Rules:

* Only the first target of YOUR scope file is asked. Every request goes
  through qa.apiclient.ScopeClient. A link to another site is never
  followed, and a redirect is only followed when it stays on the site.
* Only GET requests. The check never sends a form and never logs in.
* It keeps the limits of the scope file and its own page limit.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from qa import browsercheck
from qa.apiapp import AppError, TestApp
from qa.apiclient import ApiResponse, ScopeClient
from qa.fingerprint import api_finding_fingerprint
from qa.models import Finding, FindingKind, NotTested, ProofLevel, SandboxLevel, Severity, WebConfig
from qa.safe_text import one_line
from qa.scope import LimitReached, ScopeError, Target, load_scope

AREA = "website check"
TOOL = "web"
REPLAYS = 2
APP_LOG = "web-app.log"
MAX_LINKS_PER_PAGE = 200
# Header -> what it is for, in simple words.
HEADERS: dict[str, str] = {
    "content-security-policy": "it tells the browser which scripts may run, and stops many script attacks",
    "x-content-type-options": "it stops the browser from guessing the type of a file",
    "referrer-policy": "it limits what other sites learn about your addresses",
}
FRAME_WORDS = "it stops other sites from showing your page inside their own page (clickjacking)"
HTTPS_WORDS = "it tells the browser to use https only"


@dataclass
class WebStage:
    findings: list[Finding] = field(default_factory=list)
    not_tested: list[NotTested] = field(default_factory=list)
    incomplete: bool = False  # True: older website findings must stay known
    detail: dict[str, Any] = field(default_factory=dict)
    pages: list[str] = field(default_factory=list)  # the paths of the HTML pages that loaded
    pictures: list[tuple[str, Path]] = field(default_factory=list)  # (screen size, picture file)
    tls_failed: bool = False  # the certificate of the site could not be checked from this machine


class _Skip(Exception):
    """The check cannot go on. The text is the reason for "not tested"."""


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a" and len(self.found) < MAX_LINKS_PER_PAGE:
            self.found += [value for name, value in attrs if name == "href" and value]


def same_site_path(link: str, page: str) -> str | None:
    """The path of a link when it stays on this site. None for a link to another site."""
    try:
        parts = urllib.parse.urlsplit(link.strip())
    except ValueError:
        return None
    if parts.scheme or parts.netloc or link.strip().startswith(("//", "\\")):
        return None  # another site, or mailto:, tel:, javascript:
    path = urllib.parse.urlsplit(urllib.parse.urljoin(page, parts.path or page)).path
    return path if path.startswith("/") else None


def _finding(check: str, path: str, key: str, severity: Severity, message: str, answer: ApiResponse | None, proven: bool) -> Finding:
    status = "no answer" if answer is None or answer.status == 0 else f"answer: status {answer.status}"
    return Finding(
        fingerprint=api_finding_fingerprint(f"web.{check}", "GET", path, key),
        kind=FindingKind.WEB,
        tool=TOOL,
        rule_id=f"web.{check}",
        severity=severity,
        path=f"GET {one_line(path, 200)}",
        message=one_line(message, 400),
        snippet=f"GET {one_line(path, 200)}\n{status}",
        proof_level=ProofLevel.REPRODUCED if proven else ProofLevel.TOOL_REPORTED,
    )


def _is_html(answer: ApiResponse) -> bool:
    return "html" in answer.headers.get("content-type", "").lower()


def _crawl(
    config: WebConfig,
    client: ScopeClient,
    target: Target,
    stage: WebStage,
    allowed: Callable[[str], bool] | None = None,
) -> None:
    queue = [path for path in config.pages if path.startswith("/")] or ["/"]
    linked_from: dict[str, str] = {}
    seen: set[str] = set()
    headers_seen: set[str] = set()  # each missing header is reported once, for the first page
    pages = 0

    def add(finding: Finding) -> None:
        if all(finding.fingerprint != old.fingerprint for old in stage.findings):
            stage.findings.append(finding)

    while queue and pages < config.max_pages:
        path = queue.pop(0)
        if path in seen:
            continue
        seen.add(path)
        if allowed is not None and not allowed(path):
            continue  # robots.txt of the site asks not to read this page
        try:
            answer = client.request(target, "GET", path)
        except LimitReached as err:
            raise _Skip(f"{err} {len(queue) + 1} page(s) were not asked.") from None
        except ScopeError:
            continue  # a link that the scope does not allow is not followed
        pages += 1
        source = f" The page {linked_from[path]} links to it." if path in linked_from else ""
        if answer.error == "refused" and pages == 1:
            raise _Skip("The site does not accept connections.")
        if answer.error == "tls":
            # Not a finding: it can be the list of certificates of this machine. The caller says so.
            stage.tls_failed = True
            break
        if answer.status == 0 or answer.status >= 400:
            again = 0
            for _ in range(REPLAYS):
                later = client.request(target, "GET", path)
                again += int(later.status == answer.status)
            what = "gave no answer" if answer.status == 0 else f"answered with status {answer.status}"
            check = "no-answer" if answer.status == 0 else "broken-page"
            severity = Severity.HIGH if answer.status == 0 or answer.status >= 500 else Severity.MEDIUM
            message = f"The page {path} {what}.{source} It was the same in {again} of {REPLAYS} more tries."
            add(_finding(check, path, "", severity, message, answer, again == REPLAYS))
            continue
        if 300 <= answer.status < 400:
            moved = same_site_path(answer.headers.get("location", ""), path)
            if moved is not None and moved not in seen:
                queue.append(moved)
                linked_from.setdefault(moved, path)
            continue
        if answer.seconds > config.slow_s:
            message = f"The page {path} took {answer.seconds:.1f} seconds. The limit is {config.slow_s:g}."
            add(_finding("slow", path, "", Severity.LOW, message, answer, False))
        if not _is_html(answer):
            continue
        stage.pages.append(path)
        sent = answer.headers
        missing = [(name, words) for name, words in HEADERS.items() if name not in sent]
        if "x-frame-options" not in sent and "frame-ancestors" not in sent.get("content-security-policy", ""):
            missing.append(("x-frame-options", FRAME_WORDS))
        if target.scheme == "https" and "strict-transport-security" not in sent:
            missing.append(("strict-transport-security", HTTPS_WORDS))
        for name, words in missing:
            if name not in headers_seen:
                headers_seen.add(name)
                message = f"The site does not send the header {name} (seen on the page {path}). What it is for: {words}."
                add(_finding("missing-header", "(the site)", name, Severity.LOW, message, answer, False))
        cookie = sent.get("set-cookie", "")
        if cookie:
            name = one_line(cookie.split("=")[0], 60)
            flags = cookie.lower()
            lacks = [flag for flag, mark in (("HttpOnly", "httponly"), ("SameSite", "samesite")) if mark not in flags]
            if target.scheme == "https" and "secure" not in flags:
                lacks.append("Secure")
            if lacks:
                message = f"The cookie {name} (set on the page {path}) has no {' and no '.join(lacks)}. A script or another site can then use it."
                add(_finding("cookie", "(the site)", name, Severity.MEDIUM, message, answer, False))
        parser = _Links()
        try:
            parser.feed(answer.text)
        except Exception:  # noqa: BLE001 - a broken page is not a reason to stop
            pass
        for link in parser.found:
            found = same_site_path(link, path)
            if found is not None and found not in seen and found not in queue:
                queue.append(found)
                linked_from.setdefault(found, path)
    stage.detail.update(pages=pages, left=len(queue), requests=client.requests_sent)
    if queue:
        stage.not_tested.append(
            NotTested(area=AREA, reason=f"{pages} page(s) were checked. {len(queue)} more were found but not asked: the limit is {config.max_pages}.")
        )


# Files that must never be public. (path, a text that the real file has, what it is)
PRIVATE_FILES = (
    ("/.env", "=", "a file with settings and often passwords (.env)"),
    ("/.git/config", "[core]", "the settings of the git repository (.git/config)"),
    ("/.git/HEAD", "ref:", "the git repository of the site (.git/HEAD)"),
)


def private_files(client: ScopeClient, target: Target) -> list[Finding]:
    """Ask for files that must not be public. Only for your own site (the scope file).

    A site that answers every address with its start page is not counted:
    the file must look like the real file, and not like a web page. The
    content of a found file is never kept.
    """
    found: list[Finding] = []
    for path, mark, what in PRIVATE_FILES:
        answer = client.request(target, "GET", path)
        body = answer.text[:2000]
        if answer.status == 200 and mark in body and "<html" not in body.lower() and "<!doctype" not in body.lower():
            message = f"The file {path} can be downloaded by anyone. It is {what}. Its content is not kept in this report."
            found.append(_finding("public-file", path, "", Severity.CRITICAL, message, answer, True))
    return found


def _extras(config: WebConfig, client: ScopeClient, target: Target, address: str, out_dir: Path, stage: WebStage) -> None:
    """What only your own site gets: private files, the browser, and the words that must be there."""
    if config.private_files:
        stage.findings += private_files(client, target)
    if not config.browser:
        return
    pages = stage.pages[: config.browser_pages]
    if not pages:
        return
    result = browsercheck.check_pages(
        target.origin + target.prefix,
        target.host,
        target.port,
        address,
        pages,
        config.devices,
        out_dir / "web-pictures",
        https=target.scheme == "https",
        local=target.is_local,
    )
    stage.findings += result.findings
    stage.not_tested += result.not_tested
    stage.pictures += result.pictures
    if result.texts:
        stage.findings += browsercheck.missing_texts(config.expect, result.texts)
    stage.detail.update(browser_pages=result.pages, pictures=len(result.pictures))


def run_web_stage(
    config: WebConfig, scope_path: Path, work_dir: Path, out_dir: Path, sandbox: SandboxLevel, environ: Mapping[str, str]
) -> WebStage:
    """Check the site of one run. Never raises: a problem becomes a "not tested" line."""
    stage = WebStage(detail={"pages": 0, "left": 0, "requests": 0})
    try:
        try:
            scope = load_scope(scope_path)
            target = scope.target[0]
            client = ScopeClient(scope, timeout_s=config.request_timeout_s)
            address = client.pin(target)
            client.prove(target)
        except ScopeError as err:
            raise _Skip(str(err)) from None
        if config.start:
            if sandbox is not SandboxLevel.NONE or not target.is_local:
                raise _Skip('The start command of the website check needs the sandbox backend "none" and a target on this machine.')
            try:
                with TestApp(config.start, work_dir, out_dir / APP_LOG, environ) as app:
                    app.wait_until_listening(address, target.port, config.start_timeout_s)
                    _crawl(config, client, target, stage)
                    _extras(config, client, target, address, out_dir, stage)
            except AppError as err:
                raise _Skip(f"{err} Its output is in the file {APP_LOG} of this run.") from None
        else:
            _crawl(config, client, target, stage)
            _extras(config, client, target, address, out_dir, stage)
    except (_Skip, ScopeError) as skip:  # ScopeError: the limit was reached in the middle of a page
        stage.incomplete = True
        stage.not_tested.append(NotTested(area=AREA, reason=str(skip)))
    stage.detail["findings"] = len(stage.findings)
    return stage
