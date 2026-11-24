"""Look at a website in a real browser: the page as the user sees it, at the size of a desktop, a tablet or a phone.

The browser is Microsoft Edge, Google Chrome or Chromium, started without
a window ("headless"). Nothing is installed: the tool uses the browser
that is on the machine. Without one, this part is skipped and the report
says so.

Two things are asked of the browser:

* the page after its scripts ran (the "DOM"), to find what only a script
  builds, and to check the page as a user gets it,
* a picture of the page at each screen size, as proof.

The browser can only reach the site that is checked:

* every address goes to a proxy that does not exist, so it fails, except
  the host of the site (and that host is fixed to the address that the
  tool already checked),
* the browser gets its own empty profile, so no cookie, login or history
  of the user is used, and the profile is removed after each start.

No form is sent, nothing is clicked, nothing is typed.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

from qa.fingerprint import api_finding_fingerprint
from qa.models import Finding, FindingKind, NotTested, ProofLevel, Severity
from qa.safe_text import one_line
from qa.sandbox import IS_WINDOWS, _run_process

AREA = "browser check"
TOOL = "browser"
DEAD_PROXY = "http://127.0.0.1:9"  # nothing listens there: every request through it fails
SCRIPT_TIME_MS = 4000  # how long the scripts of a page may run before the page is read
TIMEOUT_S = 45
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


def browser_args(executable: str, host: str, port: int, address: str, profile: Path, size: tuple[int, int]) -> list[str]:
    """The command line of one start. It locks the browser to one host."""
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
        f"--user-data-dir={profile}",
        f"--window-size={size[0]},{size[1]}",
        f"--virtual-time-budget={SCRIPT_TIME_MS}",
        # Only this host and port are reached directly. Everything else goes to a proxy that does
        # not exist. "<-loopback>" must come first: then also other ports of this machine go there.
        f"--proxy-server={DEAD_PROXY}",
        f"--proxy-bypass-list=<-loopback>;{host}:{port}",
    ]
    if host != address:
        # The name is fixed to the address that was checked, so it cannot point elsewhere later.
        args.append(f"--host-resolver-rules=MAP {host} {address}")
    return args


@dataclass
class _Run:
    ok: bool
    text: str = ""


def _start(args: Sequence[str], timeout_s: float) -> _Run:
    try:
        out = _run_process(list(args), timeout_s, cwd=None, env=dict(os.environ))
    except OSError:
        return _Run(False)
    return _Run(out.exit_code == 0 and not out.timed_out, out.stdout)


def render(executable: str, url: str, host: str, port: int, address: str, size: tuple[int, int], timeout_s: float = TIMEOUT_S) -> str | None:
    """The page after its scripts ran, or None when the browser could not load it."""
    with tempfile.TemporaryDirectory(prefix="qa-browser-") as profile:
        run = _start([*browser_args(executable, host, port, address, Path(profile), size), "--dump-dom", url], timeout_s)
    return run.text if run.ok and "<" in run.text else None


def picture(
    executable: str, url: str, host: str, port: int, address: str, size: tuple[int, int], target: Path, timeout_s: float = TIMEOUT_S
) -> bool:
    """A picture of the page at this screen size. True when the file was made."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix="qa-browser-") as profile:
        _start([*browser_args(executable, host, port, address, Path(profile), size), f"--screenshot={target}", url], timeout_s)
    return target.is_file() and target.stat().st_size > 0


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


def _finding(check: str, path: str, severity: Severity, message: str) -> Finding:
    return Finding(
        fingerprint=api_finding_fingerprint(f"web.{check}", "GET", path),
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
    """Open each page in the browser, check it, and take one picture of the start page per screen size."""
    result = BrowserResult()
    executable = executable or find_browser()
    if executable is None:
        result.not_tested.append(
            NotTested(area=AREA, reason="No browser (Edge, Chrome or Chromium) was found on this machine. Pages built by scripts and the screen sizes were not checked.")
        )
        return result
    base = base_url.rstrip("/")
    for path in paths:
        html = render(executable, base + path, host, port, address, DEVICES["desktop"])
        if html is None:
            result.not_tested.append(NotTested(area=AREA, reason=f"The browser could not load the page {one_line(path, 100)}."))
            continue
        result.pages += 1
        facts = read_page(html)
        result.texts[path] = facts.text
        result.findings += page_findings(path, facts, https, local)
    start = paths[0] if paths else "/"
    for device in devices:
        size = DEVICES.get(device)
        if size is None:
            continue
        target = picture_dir / f"{device}.png"
        if picture(executable, base + start, host, port, address, size, target):
            result.pictures.append((device, target))
        else:
            result.not_tested.append(NotTested(area=AREA, reason=f"The picture at {device} size could not be made."))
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
