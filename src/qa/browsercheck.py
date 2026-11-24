"""Look at a website in a real browser: the page as the user sees it, at the size of a desktop, a tablet or a phone.

The browser is Microsoft Edge, Google Chrome or Chromium, started without
a window ("headless"). Nothing is installed: the tool uses the browser
that is on the machine, and drives it with the DevTools protocol
(qa.devtools). Without a browser, this part is skipped and the report
says so.

For every page and every screen size the browser reports:

* script errors, and files of the site that could not be loaded,
* whether the page is wider than the screen (users must scroll sideways),
* how long the page needed to load,
* the page as its scripts built it (titles, picture texts, form labels,
  the phone setting, http files on an https page, passwords without https),
* a picture of the start page, as proof.

The browser can only reach the site that is checked:

* every address goes to a proxy that does not exist, so it fails, except
  the host and port of the site (and that host is fixed to the address
  that the tool already checked). Files of other sites (fonts, analytics,
  libraries from a CDN) are not loaded. The report says how many,
* the browser gets its own empty profile, so no cookie, login or history
  of the user is used, and the profile is removed after the check.

No form is sent, nothing is clicked, nothing is typed.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

from qa import devtools
from qa.fingerprint import api_finding_fingerprint
from qa.models import Finding, FindingKind, NotTested, ProofLevel, Severity
from qa.safe_text import one_line
from qa.sandbox import IS_WINDOWS

AREA = "browser check"
TOOL = "browser"
DEAD_PROXY = "http://127.0.0.1:9"  # nothing listens there: every request through it fails
SLOW_LOAD_MS = 5000
DEVICES: dict[str, tuple[int, int]] = {"desktop": (1366, 900), "tablet": (820, 1180), "phone": (390, 844)}
_WINDOWS_BROWSERS = (
    r"Microsoft\Edge\Application\msedge.exe",
    r"Google\Chrome\Application\chrome.exe",
)
_OTHER_BROWSERS = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "microsoft-edge")
_SKIP_INPUTS = frozenset({"hidden", "submit", "button", "reset", "image"})


def find_browser() -> str | None:
    """The path of a browser that can run headless, or None."""
    if IS_WINDOWS:
        roots = [os.environ.get(name, "") for name in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
        for root in filter(None, roots):
            for relative in _WINDOWS_BROWSERS:
                candidate = Path(root) / relative
                if candidate.is_file():
                    return str(candidate)
        return None
    return next((found for name in _OTHER_BROWSERS if (found := shutil.which(name))), None)


def browser_args(executable: str, host: str, port: int, address: str) -> list[str]:
    """The command line of the browser. It locks the browser to one host and port."""
    args = [
        executable,
        "--headless=new",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-sync",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-default-apps",
        "--mute-audio",
        "--hide-scrollbars",
        # Only this host and port are reached directly. Everything else goes to a proxy that does
        # not exist. "<-loopback>" must come first: then also other ports of this machine go there.
        f"--proxy-server={DEAD_PROXY}",
        f"--proxy-bypass-list=<-loopback>;{host}:{port}",
    ]
    if host != address:
        # The name is fixed to the address that was checked, so it cannot point elsewhere later.
        args.append(f"--host-resolver-rules=MAP {host} {address}")
    return args


# --------------------------------------------------------------------------
# Checks on the page as the browser built it
# --------------------------------------------------------------------------


@dataclass
class PageFacts:
    title: str = ""
    viewport: bool = False
    images_without_alt: int = 0
    fields_without_label: int = 0
    password_fields: int = 0
    insecure_files: list[str] = field(default_factory=list)  # http:// files on the page
    insecure_forms: int = 0  # forms that send to an http:// address
    text: str = ""  # the visible text, in small letters
    links: list[str] = field(default_factory=list)


class _Reader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.facts = PageFacts()
        self._labels_for: set[str] = set()
        self._fields: list[tuple[str, bool]] = []  # (id, has a label already)
        self._in_label = 0
        self._in_title = False
        self._skip = 0  # inside <script> or <style>
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = {name: (value or "") for name, value in attrs}
        facts = self.facts
        if tag in ("script", "style", "noscript"):
            self._skip += 1
        if tag == "title":
            self._in_title = True
        elif tag == "meta" and found.get("name", "").lower() == "viewport":
            facts.viewport = True
        elif tag == "img" and "alt" not in found:
            facts.images_without_alt += 1
        elif tag == "label":
            self._in_label += 1
            if found.get("for"):
                self._labels_for.add(found["for"])
        elif tag in ("input", "select", "textarea"):
            kind = found.get("type", "text").lower()
            if tag != "input" or kind not in _SKIP_INPUTS:
                named = bool(found.get("aria-label") or found.get("aria-labelledby") or found.get("title"))
                self._fields.append((found.get("id", ""), named or self._in_label > 0))
            if kind == "password":
                facts.password_fields += 1
        elif tag == "form" and found.get("action", "").lower().startswith("http://"):
            facts.insecure_forms += 1
        elif tag == "a" and found.get("href"):
            facts.links.append(found["href"])
        for name in ("src", "href"):
            value = found.get(name, "")
            if value.lower().startswith("http://") and tag in ("script", "img", "link", "iframe", "audio", "video", "source"):
                facts.insecure_files.append(one_line(value, 120))

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript") and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag == "label" and self._in_label:
            self._in_label -= 1

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.facts.title += data
        elif not self._skip:
            self._text.append(data)

    def done(self) -> PageFacts:
        self.facts.fields_without_label = sum(1 for ident, has in self._fields if not has and ident not in self._labels_for)
        self.facts.title = " ".join(self.facts.title.split())
        self.facts.text = " ".join(" ".join(self._text).split()).lower()
        return self.facts


def read_page(html: str) -> PageFacts:
    reader = _Reader()
    try:
        reader.feed(html)
        reader.close()
    except Exception:  # noqa: BLE001 - a broken page is read as far as it goes
        pass
    return reader.done()


def _finding(check: str, path: str, severity: Severity, message: str, key: str = "") -> Finding:
    return Finding(
        fingerprint=api_finding_fingerprint(f"web.{check}", "GET", path, key),
        kind=FindingKind.WEB,
        tool=TOOL,
        rule_id=f"web.{check}",
        severity=severity,
        path=f"GET {one_line(path, 200)}",
        message=one_line(message, 400),
        snippet=f"GET {one_line(path, 200)}\nseen in the browser",
        proof_level=ProofLevel.TOOL_REPORTED,
    )


def page_findings(path: str, facts: PageFacts, https: bool, local: bool) -> list[Finding]:
    """Problems of one page, from what the browser built."""
    found: list[Finding] = []
    if not facts.title:
        found.append(_finding("no-title", path, Severity.LOW, f"The page {path} has no title."))
    if not facts.viewport:
        found.append(_finding("no-viewport", path, Severity.MEDIUM, f"The page {path} has no viewport setting, so a phone shows it as a small desktop page."))
    if facts.images_without_alt:
        found.append(_finding("image-alt", path, Severity.LOW, f"The page {path} has {facts.images_without_alt} picture(s) without a text alternative (alt)."))
    if facts.fields_without_label:
        found.append(_finding("form-label", path, Severity.LOW, f"The page {path} has {facts.fields_without_label} form field(s) without a label."))
    if https and facts.insecure_files:
        sample = ", ".join(facts.insecure_files[:3])
        found.append(_finding("mixed-content", path, Severity.MEDIUM, f"The https page {path} loads {len(facts.insecure_files)} file(s) over http, for example {sample}."))
    if facts.password_fields and (facts.insecure_forms or (not https and not local)):
        found.append(_finding("password-http", path, Severity.HIGH, f"The page {path} has a password field, and the password is sent without https."))
    return found


@dataclass
class BrowserResult:
    findings: list[Finding] = field(default_factory=list)
    not_tested: list[NotTested] = field(default_factory=list)
    pictures: list[tuple[str, Path]] = field(default_factory=list)  # (screen size, file)
    texts: dict[str, str] = field(default_factory=dict)  # path -> visible text
    pages: int = 0


def visit_findings(path: str, visits: Sequence[devtools.Visit], https: bool, local: bool) -> list[Finding]:
    """Problems of one page, from its visits at the screen sizes. The first visit also has the page itself."""
    found: list[Finding] = []
    loaded = [visit for visit in visits if not visit.error]
    if not loaded:
        return found
    if loaded[0].html:
        found += page_findings(path, read_page(loaded[0].html), https, local)
    errors = list(dict.fromkeys(error for visit in loaded for error in visit.script_errors))
    other = any(visit.other_sites for visit in loaded)
    if errors:
        maybe = " The check does not load files of other sites; such an error can come from that." if other else ""
        message = f"The page {path} has {len(errors)} script error(s), for example: {one_line(errors[0], 160)}.{maybe}"
        found.append(_finding("script-error", path, Severity.LOW if other else Severity.MEDIUM, message))
    failed = list(dict.fromkeys(item for visit in loaded for item in visit.failed_files))
    if failed:
        sample = ", ".join(failed[:3])
        message = f"The page {path} loads {len(failed)} file(s) of this site that fail, for example {sample}."
        found.append(_finding("failed-file", path, Severity.MEDIUM, message))
    for visit in loaded:
        if visit.page_width > visit.screen_width + 4:
            severity = Severity.LOW if visit.device == "desktop" else Severity.MEDIUM
            message = (
                f"At {visit.device} size ({visit.screen_width} px) the page {path} is {visit.page_width} px wide, "
                "so users must scroll sideways."
            )
            found.append(_finding("too-wide", path, severity, message, visit.device))
    first = loaded[0]
    if first.load_ms > SLOW_LOAD_MS:
        message = f"The page {path} needed {first.load_ms / 1000:.1f} seconds to load in the browser."
        found.append(_finding("slow-load", path, Severity.LOW, message))
    return found


@dataclass
class BrowserResult:
    findings: list[Finding] = field(default_factory=list)
    not_tested: list[NotTested] = field(default_factory=list)
    pictures: list[tuple[str, Path]] = field(default_factory=list)  # (screen size, file)
    texts: dict[str, str] = field(default_factory=dict)  # path -> visible text
    pages: int = 0


def check_pages(
    base_url: str,
    host: str,
    port: int,
    address: str,
    paths: Sequence[str],
    devices: Sequence[str],
    picture_dir: Path,
    *,
    https: bool,
    local: bool,
    executable: str | None = None,
) -> BrowserResult:
    """Open each page at each screen size, check it, and take one picture of the start page per size."""
    result = BrowserResult()
    executable = executable or find_browser()
    if executable is None:
        reason = "No browser (Edge, Chrome or Chromium) was found on this machine. Pages built by scripts and the screen sizes were not checked."
        result.not_tested.append(NotTested(area=AREA, reason=reason))
        return result
    chosen = [device for device in DEVICES if device in devices] or ["desktop"]
    base = base_url.rstrip("/")
    start = paths[0] if paths else "/"
    other_sites: list[str] = []
    try:
        with devtools.Browser(browser_args(executable, host, port, address), host, port) as browser:
            for path in paths:
                visits = [
                    browser.visit(base + path, device, DEVICES[device], want_html=index == 0, want_picture=path == start)
                    for index, device in enumerate(chosen)
                ]
                loaded = [visit for visit in visits if not visit.error]
                if not loaded:
                    result.not_tested.append(NotTested(area=AREA, reason=f"The browser could not open the page {one_line(path, 100)}."))
                    continue
                result.pages += 1
                if loaded[0].html:
                    result.texts[path] = read_page(loaded[0].html).text
                result.findings += visit_findings(path, visits, https, local)
                other_sites += [item for visit in loaded for item in visit.other_sites]
                for visit in loaded:
                    if visit.picture:
                        target = picture_dir / f"{visit.device}.png"
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(visit.picture)
                        result.pictures.append((visit.device, target))
    except devtools.BrowserError as err:
        result.not_tested.append(NotTested(area=AREA, reason=f"The browser part stopped. {err}"))
    other_sites = list(dict.fromkeys(other_sites))
    if other_sites:
        sample = ", ".join(one_line(item, 60) for item in other_sites[:2])
        reason = (
            f"The pages wanted {len(other_sites)} file(s) from other sites (for example {sample}). The browser of the "
            "check only reaches the checked site, so these were not loaded and the pictures can look a little different."
        )
        result.not_tested.append(NotTested(area=AREA, reason=reason))
    return result


def missing_texts(wanted: Sequence[str], texts: dict[str, str]) -> list[Finding]:
    """A finding for every word or phrase that no checked page shows."""
    every = " ".join(texts.values())
    found: list[Finding] = []
    for phrase in wanted:
        clean = one_line(phrase, 80).strip()
        if clean and clean.lower() not in every:
            message = f'No checked page shows "{clean}".'
            found.append(
                Finding(
                    fingerprint=api_finding_fingerprint("web.missing-text", "GET", "(the site)", clean.lower()),
                    kind=FindingKind.WEB,
                    tool=TOOL,
                    rule_id="web.missing-text",
                    severity=Severity.MEDIUM,
                    path="GET (the site)",
                    message=message,
                    snippet=f"looked for: {clean}\nin {len(texts)} page(s)",
                    proof_level=ProofLevel.TOOL_REPORTED,
                )
            )
    return found
