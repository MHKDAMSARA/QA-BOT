"""The pages of the web hub, as HTML.

PLAN.md, section 7, Phase 4, "Hardening": "scanner output, server
responses and model text are always shown as plain text".

How that is kept here: a page is never made by gluing strings. It is
built with ``el()``. Every piece of text that goes into ``el()`` is
escaped, unless it is a ``Safe`` value, and a ``Safe`` value can only
come out of ``el()`` or ``text()``. So a test name or an answer of a
model that holds ``<script>`` is shown as those characters. It is never
run. The pages also have no script of their own: every action is a
plain form.
"""

from __future__ import annotations

import hashlib
import html
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from urllib.parse import urlencode

TITLE = "QA Bot"
# The main parts, in the top bar. The code checks have their own row of tabs.
TABS = (("Projects", "/"), ("Bugs", "/bugs"), ("Website audit", "/new"), ("Code checks", "/dashboard"), ("Machines", "/machines"))
CODE_TABS = (("Overview", "/dashboard"), ("Runs", "/runs"), ("Review", "/review"), ("Ask", "/ask"), ("Status", "/status"))
_VOID = frozenset({"input", "br", "meta", "link", "hr", "img"})


class Safe(str):
    """HTML that is safe to send: every text in it was escaped."""

    __slots__ = ()


def text(value: object) -> Safe:
    return Safe(html.escape(str(value), quote=True))


def el(tag: str, *children: object, **attrs: object) -> Safe:
    """One HTML element. ``tag`` and the attribute names come from this code, never from data."""
    parts = [f"<{tag}"]
    for name, value in attrs.items():
        if value is None or value is False:
            continue
        name = name.rstrip("_").replace("_", "-")
        parts.append(f" {name}" if value is True else f' {name}="{html.escape(str(value), quote=True)}"')
    parts.append(">")
    if tag not in _VOID:
        parts += [child if isinstance(child, Safe) else html.escape(str(child), quote=True) for child in children]
        parts.append(f"</{tag}>")
    return Safe("".join(parts))


def join(parts: Iterable[object]) -> Safe:
    return Safe("".join(part if isinstance(part, Safe) else html.escape(str(part), quote=True) for part in parts))


def link(label: str, path: str, **query: str) -> Safe:
    """A link to a page of the hub itself. ``path`` comes from this code."""
    return el("a", label, href=path + ("?" + urlencode(query) if query else ""))


def hidden(name: str, value: str) -> Safe:
    return el("input", type="hidden", name=name, value=value)


def form(action: str, csrf: str, *children: object, **attrs: object) -> Safe:
    """A form that changes something. It always carries the secret value of the session."""
    return el("form", hidden("csrf", csrf), *children, method="post", action=action, **attrs)


def page(
    title: str,
    body: Safe,
    *,
    csrf: str = "",
    active: str = "",
    stopped: bool = False,
    wide: bool = False,
    refresh: int = 0,
    visitor_links: bool = False,
    script: bool = False,
    head: Safe | None = None,
) -> bytes:
    """A whole page. With ``csrf`` (a logged-in device) it has the top bar and the log-out button.

    ``script``: the page loads the one script file of the tool (/static/app.js). Only
    the pages of the AI QA engineer do; their answers carry a policy that allows it.
    ``head``: the head of the page (a title and buttons); the default is ``title``.
    """
    parts = [
        el("meta", charset="utf-8"),
        el("meta", name="viewport", content="width=device-width, initial-scale=1"),
        el("title", f"{title} · {TITLE}"),
        # The address changes when the style changes, so a browser never shows an old style.
        el("link", rel="stylesheet", href=f"/static/hub.css?v={style_version()}"),
        el("link", rel="manifest", href="/static/manifest.webmanifest"),
        el("link", rel="icon", href="/static/icon.svg"),
        # A page that waits for a result asks again by itself. This needs no script.
        el("meta", http_equiv="refresh", content=str(refresh)) if refresh else Safe(""),
    ]
    if script:
        parts.append(el("script", src=f"/static/app.js?v={script_version()}", defer=True))
        if csrf:
            parts.append(el("meta", name="csrf", content=csrf))  # the script sends it with every change
    page_head = el("head", *parts)
    if csrf:
        section = "/dashboard" if active in {path for _name, path in CODE_TABS} else active
        tabs = [el("a", name, href=path, class_="tab on" if path == section else "tab") for name, path in TABS]
        logout = form("/logout", csrf, el("button", "Log out", type="submit", class_="quiet"), class_="logout")
        new = el("a", "New test", href="/test/new", class_="btn primary")
        brand = el("a", logo(), el("span", TITLE), href="/", class_="brand")
        top = el("header", el("div", brand, el("nav", *tabs, class_="tabs", aria_label="Main"), el("div", new, logout, class_="top-end"), class_="top-in"), class_="top")
        sub = Safe("")
        if section == "/dashboard":
            sub = el("nav", *[el("a", name, href=path, class_="on" if path == active else "") for name, path in CODE_TABS], class_="sub")
        warn = el("p", "Stopped by you: no new code run is started. Turn it on again on the Status page.", class_="warn") if stopped else Safe("")
        heading = head if head is not None else el("div", el("div", el("h1", title)), class_="page-head")
        content = el("main", heading, sub, warn, body, class_="wrap")
        document = "<!doctype html>" + el("html", page_head, el("body", top, content, class_="app"), lang="en")
    else:
        links = el("nav", link("Check a site", "/"), link("Log in", "/login"), class_="visitor") if visitor_links else Safe("")
        brand = el("div", el("div", logo(), el("span", TITLE), class_="brand"), links, class_="solo-head")
        card = el("main", brand, el("h1", title), body, class_="solo wide" if wide else "solo")
        document = "<!doctype html>" + el("html", page_head, el("body", card, class_="plain top" if wide else "plain"), lang="en")
    return document.encode("utf-8")


def script_version() -> str:
    from qa.studio.assets import APP_JS  # here, so the hub works without the studio being loaded first

    return hashlib.sha256(APP_JS.encode("utf-8")).hexdigest()[:10]


def logo() -> Safe:
    """The small mark of the hub: a check in a rounded square."""
    return el(
        "svg",
        el("rect", width="32", height="32", rx="9", class_="logo-box"),
        el("path", d="M9 17l5 5 10-11", class_="logo-mark"),
        viewBox="0 0 32 32",
        class_="logo",
        aria_hidden="true",
    )


def ring(percent: int, label: str, kind: str = "") -> Safe:
    """A ring chart: how much of a whole. Drawn with SVG, no script."""
    percent = max(0, min(100, percent))
    around = 213.6  # the length of a circle with radius 34
    return el(
        "div",
        el(
            "svg",
            el("circle", cx="42", cy="42", r="34", class_="ring-back"),
            el(
                "circle",
                cx="42",
                cy="42",
                r="34",
                class_=f"ring-front {kind}".strip(),
                stroke_dasharray=f"{around * percent / 100:.1f} {around}",
                transform="rotate(-90 42 42)",
            ),
            el("text", f"{percent}%", x="42", y="47", class_="ring-text"),
            viewBox="0 0 84 84",
            class_="ring",
            role="img",
            aria_label=f"{label}: {percent} percent",
        ),
        el("span", label),
        class_="ring-box",
    )


def bar(share: int, kind: str = "") -> Safe:
    """A flat bar: a share of 100."""
    share = max(0, min(100, share))
    return el(
        "svg",
        el("rect", width="100", height="6", rx="3", class_="bar-back"),
        el("rect", width=str(share), height="6", rx="3", class_=f"bar-front {kind}".strip()),
        viewBox="0 0 100 6",
        preserveAspectRatio="none",
        class_="bar",
        aria_hidden="true",
    )


def style_version() -> str:
    return hashlib.sha256(CSS.encode("utf-8")).hexdigest()[:10]


def note(message: str, kind: str = "note") -> Safe:
    return el("p", message, class_=kind) if message else Safe("")


def block(lines: str) -> Safe:
    """Text of tools, tests and models: always as plain text, with its line breaks."""
    return el("pre", lines)


# --------------------------------------------------------------------------
# The pages
# --------------------------------------------------------------------------


def login_page(message: str = "") -> Safe:
    return join(
        [
            note(message, "warn"),
            el(
                "form",
                el("label", "Login token", for_="token"),
                el("input", type="password", name="token", id="token", autocomplete="current-password", required=True),
                el("button", "Log in", type="submit"),
                method="post",
                action="/login",
            ),
            el("p", 'The token is made on the machine of the tool, with "qa hub token".', class_="small"),
        ]
    )


@dataclass
class RunRow:
    run_id: int
    started: str
    commit: str
    status: str
    tests: str
    new: int
    trigger: str


@dataclass
class ProjectRuns:
    name: str
    rows: list[RunRow] = field(default_factory=list)
    problem: str = ""

@dataclass
class ProjectCard:
    """The numbers of the newest run of one project, for the dashboard."""

    name: str
    problem: str = ""
    run_id: int = 0
    started: str = ""
    commit: str = ""
    green: bool = False
    tests_passed: int = 0
    tests_total: int = 0
    tests_failed: int = 0
    coverage: str = "not measured"
    new: int = 0
    waiting: int = 0  # items that wait for your decision
    bugs: int = 0  # reproduced or confirmed problems, without gaps in the tests
    gaps: int = 0  # gaps in the tests
    not_tested: int = 0
    kinds: list[tuple[str, int]] = field(default_factory=list)
    # What is checked for this project: (name, is it on, a few words).
    checks: list[tuple[str, bool, str]] = field(default_factory=list)


def _tile(number: object, label: str, kind: str = "") -> Safe:
    return el("div", el("b", str(number)), el("span", label), class_=f"tile {kind}".strip())


_KIND_WORDS = {
    "api": "API", "web": "Website", "mutant": "Gaps in the tests", "test failure": "Failing tests",
    "flaky test": "Flaky tests", "sast": "Code scan", "dependency": "Dependencies", "secret": "Secrets",
}  # fmt: skip


def _stat(number: object, label: str, kind: str = "") -> Safe:
    return el("div", el("b", str(number)), el("span", label), class_=f"stat {kind}".strip())


def _checks(card: ProjectCard) -> Safe:
    chips = [
        el("li", el("span", "ON" if on else "OFF", class_="pill good" if on else "pill off"), el("strong", name), el("small", words))
        for name, on, words in card.checks
    ]
    return el("ul", *chips, class_="checks")


def _kinds(card: ProjectCard) -> Safe:
    if not card.kinds:
        return el("p", "No findings in this run.", class_="small")
    most = max(number for _name, number in card.kinds)
    rows = [
        el(
            "li",
            el("span", _KIND_WORDS.get(name, name)),
            bar(number * 100 // most, "warn" if name == "mutant" else "bad"),
            el("b", str(number)),
        )
        for name, number in card.kinds
    ]
    return el("ul", *rows, class_="kinds")


def dashboard_page(cards: Sequence[ProjectCard], stopped: bool, csrf: str = "", working: bool = False, message: str = "") -> Safe:
    if not cards:
        return note('No project yet. On the machine of the tool, use "qa auto" in a project folder.')
    ready = [card for card in cards if not card.problem]
    bugs = sum(card.bugs for card in ready)
    waiting = sum(card.waiting for card in ready)
    top = el(
        "div",
        _stat(len(cards), "projects"),
        _stat(sum(1 for card in ready if card.green), "with all tests green", "good"),
        _stat(bugs, "bugs with proof", "bad" if bugs else "good"),
        _stat(waiting, "items wait for you", "warn" if waiting else "good"),
        class_="stats",
    )
    parts: list[object] = [note(message), top]
    if working:
        parts.append(note("A run is working now. Open this page again in a minute to see the result."))
    for card in cards:
        if card.problem:
            parts.append(el("section", el("h2", card.name), note(card.problem, "warn"), class_="card"))
            continue
        state = el("span", "all tests pass" if card.green else "needs a look", class_="pill good" if card.green else "pill bad")
        run_now = form(
            "/run", csrf, hidden("project", card.name), el("button", "Run all checks now", type="submit"), class_="run"
        ) if csrf and not stopped else Safe("")
        head = el(
            "div",
            el("div", el("h2", card.name, " ", state), el("p", f"Run {card.run_id} \u00b7 commit {card.commit} \u00b7 {card.started}", class_="small")),
            run_now,
            class_="card-head",
        )
        passed = card.tests_passed * 100 // card.tests_total if card.tests_total else 0
        covered = int(card.coverage.rstrip("%")) if card.coverage.endswith("%") else 0
        rings = el(
            "div",
            ring(passed, "tests pass", "good" if card.tests_failed == 0 else "bad"),
            ring(covered, "code run by tests"),
            class_="rings",
        )
        tiles = el(
            "div",
            _tile(f"{card.tests_passed}/{card.tests_total}", "tests passed", "good" if card.tests_failed == 0 else "bad"),
            _tile(card.bugs, "bugs with proof", "bad" if card.bugs else "good"),
            _tile(card.gaps, "gaps in the tests", "warn" if card.gaps else "good"),
            _tile(card.waiting, "wait for your decision", "warn" if card.waiting else "good"),
            _tile(card.new, "new in this run", "bad" if card.new else "good"),
            _tile(card.not_tested, "areas not tested", "warn" if card.not_tested else "good"),
            class_="tiles",
        )
        parts.append(
            el(
                "section",
                head,
                el("div", rings, tiles, class_="overview"),
                el(
                    "div",
                    el("div", el("h3", "Findings by kind"), _kinds(card)),
                    el("div", el("h3", "What is checked"), _checks(card)),
                    class_="two",
                ),
                el(
                    "p",
                    link("Full report", f"/runs/{card.run_id}"),
                    link("Review the items", "/review", project=card.name),
                    link("Ask a question", "/ask", project=card.name),
                    class_="actions",
                ),
                class_="card",
            )
        )
    return join(parts)


# --------------------------------------------------------------------------
# The check of a website (also for visitors without a login)
# --------------------------------------------------------------------------


def check_form(problem: str = "", csrf: str = "") -> Safe:
    """The form to start a check. A visitor needs no login for it. With ``csrf`` it is your own check."""
    devices = [
        el("label", el("input", type="checkbox", name=f"device-{name}", value="on", checked=name != "tablet"), label)
        for name, label in (("desktop", "Desktop"), ("tablet", "Tablet"), ("phone", "Phone"))
    ]
    return join(
        [
            note(problem, "warn"),
            el(
                "form",
                hidden("csrf", csrf) if csrf else Safe(""),
                el("label", "Address of the website", for_="url"),
                el("input", type="text", name="url", id="url", placeholder="https://example.com", required=True, maxlength="300"),
                el("label", "Screen sizes"),
                el("div", *devices, class_="devices"),
                el("label", "What is the site for? (optional)", for_="purpose"),
                el(
                    "textarea",
                    name="purpose",
                    id="purpose",
                    maxlength="600",
                    placeholder="An online shop for tea. People can see prices and contact us.",
                ),
                el("label", "Words that must be on the site, with commas (optional)", for_="words"),
                el("input", type="text", name="words", id="words", maxlength="300", placeholder="Contact, Prices"),
                el("button", "Check the site", type="submit"),
                method="post",
                action="/check",
                class_="check",
            ),
        ]
    )


CHECKED = (
    "Pages that answer with an error, and broken links",
    "Slow pages",
    "Safety headers and cookies",
    "Pages built by scripts, seen in a real browser",
    "Desktop, tablet and phone size, with pictures",
    "Titles, picture texts and form labels (accessibility)",
    "Files loaded over http on an https page",
    "The words that the site should show",
)
NEVER = (
    "No form is sent, no login is tried, no attack",
    "At most 5 pages, slowly",
    "The robots.txt of the site is obeyed",
    "Only public https sites",
    "The report is only shown by its own link, and removed after a day",
)


def landing_page(problem: str = "", csrf: str = "") -> Safe:
    return join(
        [
            el(
                "p",
                "Give the address of a website. A browser inside the tool opens it, checks it, and gives you an "
                "audit report: what failed, the proof, and how to fix it.",
                class_="lead",
            ),
            check_form(problem, csrf),
            el(
                "div",
                el("section", el("h3", "What is checked"), el("ul", *[el("li", item) for item in CHECKED])),
                el("section", el("h3", "What is never done"), el("ul", *[el("li", item) for item in NEVER])),
                class_="facts",
            ),
        ]
    )


def waiting_page(state: str, url: str) -> Safe:
    if state == "waiting":
        words = "The check waits for its turn."
    else:
        words = "The browser is checking the site. This takes about a minute."
    spinner = el(
        "svg",
        el("circle", cx="25", cy="25", r="20", class_="ring-back"),
        el("path", d="M25 5a20 20 0 0 1 20 20", class_="spin-arc"),
        viewBox="0 0 50 50",
        class_="spin",
        aria_hidden="true",
    )
    return el(
        "div", spinner, el("p", el("strong", url)), el("p", words), el("p", "This page updates by itself.", class_="small"), class_="waiting"
    )


@dataclass
class IssueView:
    number: int
    severity: str
    title: str
    message: str
    evidence: str
    why: str = ""
    how: str = ""


def report_page(
    report_id: str,
    url: str,
    made: str,
    seconds: float,
    pages: Sequence[str],
    issues: Sequence[IssueView],
    pictures: Sequence[str],
    checklist: Sequence[str],
    summary: Sequence[tuple[str, Sequence[str]]],
    summary_by: str,
    notes: Sequence[str],
    error: str = "",
) -> Safe:
    if error:
        return join([el("p", el("strong", url)), note(error, "warn"), el("p", link("Check another site", "/"))])
    count = {name: sum(1 for issue in issues if issue.severity == name) for name in ("critical", "high", "medium", "low")}
    serious = count["critical"] + count["high"]
    stats = el(
        "div",
        _stat(len(pages), "pages checked"),
        _stat(serious, "serious problems", "bad" if serious else "good"),
        _stat(count["medium"], "medium problems", "warn" if count["medium"] else "good"),
        _stat(count["low"], "small problems"),
        class_="stats",
    )
    parts: list[object] = [el("p", el("strong", url), f" \u00b7 checked {made} \u00b7 {seconds:g} seconds", class_="small"), stats]
    if summary:
        items = [el("li", text, " ", el("span", ", ".join(refs), class_="refs")) for text, refs in summary]
        parts += [
            el("h2", "What to fix first"),
            el("ul", *items, class_="summary"),
            el("p", f"Written by the local model {summary_by}. A model can be wrong: the problems below are the proof.", class_="small"),
        ]
    parts.append(el("h2", f"Problems ({len(issues)})"))
    if not issues:
        parts.append(note("No problem was found in the checked pages."))
    for issue in issues:
        fix = Safe("")
        if issue.how:
            fix = el("div", el("p", el("b", "Why it matters: "), issue.why), el("p", el("b", "How to fix it: "), issue.how), class_="fix")
        parts.append(
            el(
                "section",
                el("h3", el("span", f"#{issue.number}", class_="num"), el("span", issue.severity, class_=f"pill {issue.severity}"), issue.title),
                el("p", issue.message),
                block(issue.evidence) if issue.evidence else Safe(""),
                fix,
                class_=f"issue {issue.severity}",
            )
        )
    if pictures:
        figures = [
            el("figure", el("img", src=f"/r/{report_id}/{device}.png", alt=f"The start page at {device} size"), el("figcaption", device))
            for device in pictures
        ]
        parts += [el("h2", "Pictures"), el("div", *figures, class_="shots")]
    if checklist:
        parts += [el("h2", "Words that were looked for"), el("p", ", ".join(checklist))]
    parts += [el("h2", "Checked pages"), block("\n".join(pages) or "none")]
    if notes:
        parts += [el("h2", "Not checked, and why"), el("ul", *[el("li", item) for item in notes])]
    parts.append(
        el("p", link("Download this report", f"/r/{report_id}/report.html"), link("Check another site", "/"), class_="actions")
    )
    return join(parts)


def runs_page(projects: Sequence[ProjectRuns]) -> Safe:
    if not projects:
        return note('No project is registered. Use "qa project add" on the machine of the tool.')
    parts: list[object] = []
    for project in projects:
        parts.append(el("h2", project.name))
        if project.problem:
            parts.append(note(project.problem, "warn"))
            continue
        if not project.rows:
            parts.append(note("No finished run yet."))
            continue
        head = el("tr", *[el("th", name) for name in ("Run", "Started", "Commit", "Tests", "New", "How")])
        rows = [
            el(
                "tr",
                el("td", link(f"run {row.run_id}", f"/runs/{row.run_id}")),
                el("td", row.started),
                el("td", row.commit),
                el("td", row.tests),
                el("td", str(row.new), class_="new" if row.new else None),
                el("td", f"{row.trigger}, {row.status}"),
            )
            for row in project.rows
        ]
        parts.append(el("table", head, *rows))
    return join(parts)


def run_page(report_text: str) -> Safe:
    return join([el("p", link("All runs", "/runs")), block(report_text)])


def _project_picker(path: str, projects: Sequence[str], current: str) -> Safe:
    if len(projects) < 2:
        return Safe("")
    links = [el("strong", name) if name == current else link(name, path, project=name) for name in projects]
    return el("p", "Project: ", join(_between(links, " | ")), class_="small")


def _between(items: Sequence[object], separator: str) -> list[object]:
    parts: list[object] = []
    for index, item in enumerate(items):
        if index:
            parts.append(separator)
        parts.append(item)
    return parts


@dataclass
class ReviewRow:
    item_id: str
    lines: list[str]
    said_later: bool = False


def review_page(
    project: str,
    projects: Sequence[str],
    head_line: str,
    rows: Sequence[ReviewRow],
    waiting: int,
    reasons: Sequence[str],
    csrf: str,
    message: str = "",
    problem: str = "",
) -> Safe:
    parts: list[object] = [_project_picker("/review", projects, project), note(message), note(problem, "warn")]
    if head_line:
        parts.append(el("p", head_line))
    for row in rows:
        options = [el("option", reason, value=reason) for reason in reasons]
        decide = form(
            "/review/decide",
            csrf,
            hidden("project", project),
            hidden("item", row.item_id),
            el("button", "Accept", type="submit", name="choice", value="accept"),
            el("button", "Later", type="submit", name="choice", value="later", class_="quiet"),
            el("select", *options, name="reason", aria_label="Reason for a reject"),
            el("button", "Reject", type="submit", name="choice", value="reject", class_="quiet"),
            class_="row",
        )
        title = row.item_id + ("  (you said: later)" if row.said_later else "")
        parts.append(el("section", el("h2", title), block("\n".join(row.lines)), decide, class_="item"))
    if rows:
        parts.append(el("p", "Accept means: yes, this is real. It cannot be taken back.", class_="small"))
    if waiting:
        parts.append(el("p", f"{waiting} more item(s) are waiting.", class_="small"))
    return join(parts)


def ask_page(
    project: str,
    projects: Sequence[str],
    questions: Sequence[tuple[str, str]],
    model_on: bool,
    csrf: str,
    chosen: str = "",
    typed: str = "",
    answer: str = "",
    summary: str = "",
    problem: str = "",
) -> Safe:
    options = [el("option", f"{label}", value=key, selected=key == chosen) for key, label in questions]
    if model_on:
        options.append(el("option", "My own words (the local model picks the type)", value="auto", selected=chosen == "auto"))
    fields: list[object] = [
        hidden("project", project),
        el("label", "Question", for_="question"),
        el("select", *options, name="question", id="question"),
        el("label", "Name of a test, words to search for, or your own question", for_="words"),
        el("input", type="text", name="words", id="words", value=typed, maxlength="500"),
    ]
    if model_on:
        fields.append(
            el(
                "label",
                el("input", type="checkbox", name="explain", value="on"),
                " Also a short summary by the local model. This can take a minute or more.",
                class_="check",
            )
        )
    fields.append(el("button", "Ask", type="submit"))
    parts: list[object] = [_project_picker("/ask", projects, project), form("/ask", csrf, *fields), note(problem, "warn")]
    if answer:
        parts.append(block(answer))
    if summary:
        parts.append(el("h2", "Summary"))
        parts.append(block(summary))
    return join(parts)


def status_page(
    machine: str,
    queue_lines: Sequence[str],
    scopes: Sequence[tuple[str, str]],
    backup_line: str,
    stopped: bool,
    csrf: str,
    message: str = "",
) -> Safe:
    if stopped:
        switch = form("/status/resume", csrf, el("button", "Start runs again", type="submit"))
        state = "Runs are STOPPED. The worker starts no new run."
    else:
        switch = form("/status/stop", csrf, el("button", "Stop everything", type="submit", class_="danger"))
        state = "Runs are on. The worker starts what waits in the queue."
    parts: list[object] = [note(message), el("h2", "Runs"), el("p", state), switch]
    parts += [el("h2", "Queue"), block("\n".join(queue_lines) or "Nothing waits.")]
    parts.append(el("h2", "Scope: where API requests may go"))
    parts.append(el("p", "This page only shows the scope file. It can only be changed on the machine itself.", class_="small"))
    for name, scope_text in scopes:
        parts += [el("h3", name), block(scope_text)]
    if not scopes:
        parts.append(note("No project is registered."))
    parts += [el("h2", "Backup"), el("p", backup_line), el("h2", "This machine"), block(machine)]
    return join(parts)


CSS = """\
:root {
  --bg: #f7f8fa; --surface: #ffffff; --line: #e4e7ec; --line-2: #d0d5dd;
  --ink: #101828; --ink-2: #475467; --ink-3: #667085;
  --accent: #2563eb; --accent-2: #1d4ed8; --accent-soft: #eff4ff;
  --good: #067647; --good-soft: #ecfdf3; --good-line: #abefc6;
  --bad: #b42318; --bad-soft: #fef3f2; --bad-line: #fecdca;
  --warn: #b54708; --warn-soft: #fffaeb; --warn-line: #fedf89;
  --gray-soft: #f2f4f7; --radius: 8px;
  --mono: ui-monospace, "Cascadia Mono", Consolas, monospace;
}
* { box-sizing: border-box; }
html { font-size: 14px; -webkit-text-size-adjust: 100%; }
body { font-family: system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; margin: 0; line-height: 1.5;
  background: var(--bg); color: var(--ink); }
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
h1 { font-size: 1.55rem; font-weight: 600; margin: 0; letter-spacing: -.015em; }
h2 { font-size: 1.07rem; font-weight: 600; margin: 0; }
h3 { font-size: .78rem; font-weight: 600; margin: 0 0 .6rem; color: var(--ink-3); text-transform: uppercase; letter-spacing: .05em; }
code, .mono { font-family: var(--mono); font-size: .86em; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
[hidden] { display: none !important; }

/* the frame: a top bar and one column */
header.top { background: var(--surface); border-bottom: 1px solid var(--line); position: sticky; top: 0; z-index: 10; }
.top-in { max-width: 76rem; margin: 0 auto; padding: 0 1.5rem; height: 3.5rem; display: flex; align-items: center; gap: 1.6rem; }
.brand { display: flex; align-items: center; gap: .55rem; font-weight: 650; font-size: 1.05rem; color: var(--ink); white-space: nowrap; }
.brand:hover { text-decoration: none; }
svg.logo { width: 1.6rem; height: 1.6rem; flex: none; }
.logo-box { fill: var(--ink); }
.logo-mark { fill: none; stroke: #fff; stroke-width: 3.4; stroke-linecap: round; stroke-linejoin: round; }
nav.tabs { display: flex; gap: .15rem; overflow-x: auto; scrollbar-width: none; flex: 1; min-width: 0; }
a.tab { padding: .4rem .7rem; border-radius: 6px; color: var(--ink-2); font-weight: 500; white-space: nowrap; }
a.tab:hover { background: var(--gray-soft); color: var(--ink); text-decoration: none; }
a.tab.on { color: var(--ink); background: var(--gray-soft); }
.top-end { display: flex; align-items: center; gap: .6rem; }
form.logout { margin: 0; }
nav.sub { display: flex; gap: .2rem; border-bottom: 1px solid var(--line); margin: -.4rem 0 1.4rem; overflow-x: auto; }
nav.sub a { padding: .5rem .8rem; color: var(--ink-2); border-bottom: 2px solid transparent; margin-bottom: -1px; white-space: nowrap; }
nav.sub a.on { color: var(--ink); border-bottom-color: var(--ink); }
nav.sub a:hover { text-decoration: none; color: var(--ink); }
main.wrap { max-width: 76rem; margin: 0 auto; padding: 1.8rem 1.5rem 4rem; }
.page-head { display: flex; justify-content: space-between; align-items: flex-end; gap: 1rem; flex-wrap: wrap; margin-bottom: 1.4rem; }
.page-head p { margin: .3rem 0 0; color: var(--ink-2); }
.page-head .back { display: inline-block; font-size: .9rem; margin-bottom: .3rem; color: var(--ink-3); }
.actions-row { display: flex; gap: .5rem; flex-wrap: wrap; align-items: center; }
body.plain { display: grid; place-items: center; min-height: 100vh; padding: 1rem; }
main.solo { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 2rem; width: 100%; max-width: 24rem;
  animation: enter .5s ease-out both; }
main.solo .brand { margin-bottom: 1.6rem; }
main.solo h1 { margin-bottom: .8rem; font-size: 1.3rem; }
main.solo.wide { max-width: 64rem; padding: 2rem 2.4rem; }
body.plain.top { place-items: start center; padding-top: 2.5rem; padding-bottom: 2.5rem; }
@keyframes enter { from { opacity: 0; transform: translateY(6px); } }
@media (prefers-reduced-motion: reduce) { main.solo { animation: none; } }

/* buttons and fields */
button, .btn { font: inherit; font-weight: 550; padding: .5rem .95rem; border-radius: 6px; border: 1px solid var(--line-2);
  background: var(--surface); color: var(--ink); cursor: pointer; display: inline-flex; align-items: center; gap: .4rem;
  white-space: nowrap; line-height: 1.3; transition: background .12s, border-color .12s; }
button:hover, .btn:hover { background: var(--gray-soft); text-decoration: none; }
button.primary, .btn.primary, form.check button, main.solo button { background: var(--accent); border-color: var(--accent); color: #fff; }
button.primary:hover, .btn.primary:hover, form.check button:hover, main.solo button:hover { background: var(--accent-2); border-color: var(--accent-2); }
button.quiet, .btn.quiet { background: transparent; border-color: transparent; color: var(--ink-2); }
button.quiet:hover, .btn.quiet:hover { background: var(--gray-soft); }
button.danger, .btn.danger { color: var(--bad); border-color: var(--bad-line); background: var(--surface); }
button.danger:hover, .btn.danger:hover { background: var(--bad-soft); }
.btn.small, button.small { padding: .3rem .65rem; font-size: .9rem; }
button[disabled], .btn[aria-disabled=true] { opacity: .5; pointer-events: none; }
main.solo button { width: 100%; justify-content: center; margin-top: 1.2rem; }
label { display: block; margin: 1rem 0 .35rem; color: var(--ink); font-size: .93rem; font-weight: 550; }
label.check { display: flex; gap: .55rem; align-items: flex-start; font-weight: 400; color: var(--ink-2); }
label.check input { margin-top: .25rem; }
input[type=text], input[type=password], input[type=url], input[type=email], select, textarea { font: inherit; padding: .55rem .75rem; width: 100%;
  border: 1px solid var(--line-2); border-radius: 6px; background: var(--surface); color: var(--ink); }
textarea { min-height: 6rem; resize: vertical; line-height: 1.5; }
input:focus, select:focus, textarea:focus { outline: none; border-color: var(--accent); box-shadow: 0 0 0 3px rgba(37, 99, 235, .15); }
form { margin: .5rem 0; }
form.run, form.inline { margin: 0; display: inline; }
form.row { display: flex; flex-wrap: wrap; gap: .5rem; align-items: center; margin: .8rem 0 0; }
form.row select { width: auto; }
.hint { color: var(--ink-3); font-size: .88rem; margin: .3rem 0 0; }
fieldset { border: 0; padding: 0; margin: 0; }
.field-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(14rem, 1fr)); gap: 0 1rem; }

/* surfaces */
section.card, section.item, .panel { background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius);
  padding: 1.2rem 1.4rem; margin: 0 0 1.2rem; }
.card-head { display: flex; justify-content: space-between; align-items: center; gap: 1rem; flex-wrap: wrap; margin-bottom: .8rem; }
.card-head h2 { display: flex; gap: .5rem; align-items: center; }
.grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(22rem, 1fr)); gap: 1.2rem; }
.grid-2 > .panel, .grid-2 > section.card { margin: 0; }
.muted { color: var(--ink-2); }
.faint { color: var(--ink-3); }
p.small, .small { font-size: .88rem; color: var(--ink-3); }
p.small { margin: .25rem 0 0; }
p.warn, p.note, p.info { padding: .65rem .9rem; border-radius: 6px; border: 1px solid; margin: 0 0 1rem; }
p.warn { background: var(--bad-soft); border-color: var(--bad-line); color: var(--bad); }
p.note { background: var(--good-soft); border-color: var(--good-line); color: var(--good); }
p.info { background: var(--accent-soft); border-color: #c7d7fe; color: var(--accent-2); }
pre { white-space: pre-wrap; overflow-wrap: anywhere; background: var(--gray-soft); border: 1px solid var(--line); padding: .8rem 1rem;
  border-radius: 6px; margin: .5rem 0; font-size: .86rem; font-family: var(--mono); }
.empty { text-align: center; padding: 3rem 1rem; color: var(--ink-2); }
.empty h2 { margin-bottom: .4rem; color: var(--ink); }
.empty .actions-row { justify-content: center; margin-top: 1.2rem; }

/* numbers */
.stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(9rem, 1fr)); gap: 1px; background: var(--line); border: 1px solid var(--line);
  border-radius: var(--radius); overflow: hidden; margin-bottom: 1.2rem; }
.stat { background: var(--surface); padding: .9rem 1.1rem; }
.stat b { display: block; font-size: 1.6rem; font-weight: 600; line-height: 1.2; letter-spacing: -.01em; }
.stat span { color: var(--ink-3); font-size: .88rem; }
.stat.good b { color: var(--good); }
.stat.bad b { color: var(--bad); }
.stat.warn b { color: var(--warn); }
.overview { display: flex; gap: 2rem; align-items: center; flex-wrap: wrap; margin: 1rem 0; }
.rings { display: flex; gap: 1.4rem; }
.ring-box { display: grid; justify-items: center; gap: .3rem; color: var(--ink-3); font-size: .85rem; }
svg.ring { width: 5.6rem; height: 5.6rem; }
.ring-back { fill: none; stroke: var(--gray-soft); stroke-width: 7; }
.ring-front { fill: none; stroke: var(--accent); stroke-width: 7; stroke-linecap: round; }
.ring-front.good { stroke: var(--good); }
.ring-front.bad { stroke: var(--bad); }
.ring-text { font-size: 16px; font-weight: 600; text-anchor: middle; fill: var(--ink); }
.tiles { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: .6rem; flex: 1; min-width: 16rem; }
.tile { background: var(--gray-soft); border-radius: 6px; padding: .65rem .85rem; }
.tile b { display: block; font-size: 1.3rem; font-weight: 600; line-height: 1.2; }
.tile span { color: var(--ink-3); font-size: .85rem; }
.tile.good b { color: var(--good); }
.tile.bad b { color: var(--bad); }
.tile.warn b { color: var(--warn); }
.two { display: grid; grid-template-columns: repeat(auto-fit, minmax(18rem, 1fr)); gap: 1.6rem; border-top: 1px solid var(--line); padding-top: 1.2rem; }
ul.kinds, ul.checks { list-style: none; padding: 0; margin: 0; display: grid; gap: .55rem; }
ul.kinds li { display: grid; grid-template-columns: 9rem 1fr 2rem; align-items: center; gap: .7rem; }
ul.kinds b { text-align: right; }
svg.bar { width: 100%; height: .45rem; display: block; }
.bar-back { fill: var(--gray-soft); }
.bar-front { fill: var(--accent); }
.bar-front.bad { fill: var(--bad); }
.bar-front.warn { fill: var(--warn); }
ul.checks li { display: grid; grid-template-columns: 3.2rem 9rem 1fr; align-items: baseline; gap: .5rem; }
ul.checks strong { font-weight: 600; }
ul.checks small { color: var(--ink-3); }
p.actions { display: flex; gap: 1.2rem; flex-wrap: wrap; margin: 1.2rem 0 0; font-weight: 550; }
progress { appearance: none; -webkit-appearance: none; width: 100%; height: .5rem; border: 0; border-radius: 99px; background: var(--gray-soft); overflow: hidden; display: block; }
progress::-webkit-progress-bar { background: var(--gray-soft); border-radius: 99px; }
progress::-webkit-progress-value { background: var(--accent); border-radius: 99px; transition: width .4s ease; }
progress::-moz-progress-bar { background: var(--accent); border-radius: 99px; }
progress.good::-webkit-progress-value { background: var(--good); }
progress.good::-moz-progress-bar { background: var(--good); }

/* labels of state */
.pill { display: inline-flex; align-items: center; gap: .3rem; padding: .08rem .55rem; border-radius: 99px; font-size: .8rem; font-weight: 550;
  border: 1px solid var(--line); background: var(--gray-soft); color: var(--ink-2); white-space: nowrap; vertical-align: middle; }
.pill::before { content: ""; width: .45rem; height: .45rem; border-radius: 50%; background: currentColor; opacity: .8; }
.pill.plain::before { display: none; }
.pill.good, .pill.passed, .pill.closed, .pill.ready, .pill.done { background: var(--good-soft); border-color: var(--good-line); color: var(--good); }
.pill.bad, .pill.failed, .pill.critical, .pill.high, .pill.new { background: var(--bad-soft); border-color: var(--bad-line); color: var(--bad); }
.pill.medium, .pill.warn, .pill.confirmed, .pill.stopped { background: var(--warn-soft); border-color: var(--warn-line); color: var(--warn); }
.pill.running, .pill.exploring, .pill.planning, .pill.queued, .pill.retest, .pill.fixed { background: var(--accent-soft); border-color: #c7d7fe; color: var(--accent-2); }
.pill.low, .pill.info, .pill.unknown, .pill.off, .pill.skipped, .pill.blocked, .pill.waiting { background: var(--gray-soft); border-color: var(--line); color: var(--ink-2); }

/* tables */
.table-box { background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius); overflow: auto; margin: 0 0 1.2rem; }
table { border-collapse: collapse; width: 100%; background: var(--surface); margin: 0; }
section.card table, .panel table { border: 0; }
main > table, .facts table { border: 1px solid var(--line); border-radius: var(--radius); margin: .6rem 0 1.2rem; }
th, td { text-align: left; padding: .6rem .9rem; border-bottom: 1px solid var(--line); vertical-align: top; }
th { color: var(--ink-3); font-weight: 550; font-size: .82rem; background: #fcfcfd; white-space: nowrap; }
tr:last-child td { border-bottom: 0; }
tbody tr:hover td { background: #fcfcfd; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
td.new { font-weight: 600; color: var(--bad); }
td .sub { display: block; color: var(--ink-3); font-size: .86rem; }
.code { font-family: var(--mono); font-size: .85rem; color: var(--ink-2); white-space: nowrap; }

/* the sheet of test cases */
.sheet-tools { display: flex; gap: .6rem; flex-wrap: wrap; align-items: center; margin-bottom: .8rem; }
.sheet-tools input[type=text] { width: 16rem; }
.sheet-tools select { width: auto; min-width: 11rem; }
table.sheet td:nth-child(4) { min-width: 15rem; }
table.sheet td:nth-child(7) { min-width: 15rem; color: var(--ink-2); }
table.sheet td:nth-child(8) { max-width: 16rem; font-size: .86rem; }
table.sheet td[data-edit=priority] { text-transform: capitalize; }
.sheet-box { background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius); overflow: auto; max-height: 70vh; }
table.sheet { font-size: .93rem; border-collapse: separate; border-spacing: 0; min-width: 62rem; }
table.sheet th { position: sticky; top: 0; z-index: 1; border-bottom: 1px solid var(--line); }
table.sheet td { border-bottom: 1px solid var(--line); border-right: 1px solid #f0f1f3; padding: .45rem .7rem; vertical-align: middle; }
table.sheet td.rn { color: var(--ink-3); text-align: right; font-size: .82rem; width: 2.6rem; background: #fcfcfd; }
table.sheet td[data-edit] { cursor: text; }
table.sheet td[data-edit]:hover { background: #fafbff; }
table.sheet td.sel { box-shadow: inset 0 0 0 2px var(--accent); }
table.sheet td[contenteditable=true] { box-shadow: inset 0 0 0 2px var(--accent); background: #fff; outline: none; }
table.sheet tr.off td { color: var(--ink-3); text-decoration: line-through; }
table.sheet tr.off td.rn, table.sheet tr.off td:last-child { text-decoration: none; }
table.sheet tr[hidden] { display: none; }
.kind { font-size: .82rem; color: var(--ink-2); }

/* live run and steps */
.live-grid { display: grid; grid-template-columns: minmax(0, 1.3fr) minmax(0, 1fr); gap: 1.2rem; align-items: start; }
.screen { background: var(--gray-soft); border: 1px solid var(--line); border-radius: var(--radius); display: grid; place-items: center; min-height: 20rem; overflow: hidden; }
.screen img { display: block; max-width: 100%; max-height: 70vh; }
.screen .faint { padding: 2rem; text-align: center; }
ol.feed { list-style: none; padding: 0; margin: 0; display: grid; gap: .1rem; max-height: 26rem; overflow: auto; font-size: .92rem; }
ol.feed li { display: grid; grid-template-columns: 4.2rem 1fr; gap: .6rem; padding: .35rem 0; border-bottom: 1px solid #f0f1f3; }
ol.feed time { color: var(--ink-3); font-family: var(--mono); font-size: .8rem; padding-top: .1rem; }
ol.feed li.bug span, ol.feed li.fail span { color: var(--bad); font-weight: 550; }
ol.feed li.pass span, ol.feed li.done span, ol.feed li.ready span { color: var(--good); }
ol.steps { list-style: none; padding: 0; margin: 0; counter-reset: s; }
ol.steps li { counter-increment: s; display: grid; grid-template-columns: 1.8rem 1fr; gap: .6rem; padding: .7rem 0; border-bottom: 1px solid var(--line); }
ol.steps li::before { content: counter(s); width: 1.5rem; height: 1.5rem; border-radius: 50%; background: var(--gray-soft); color: var(--ink-2);
  display: grid; place-items: center; font-size: .78rem; font-weight: 600; }
ol.steps li.failed::before { background: var(--bad-soft); color: var(--bad); }
ol.steps li.passed::before { background: var(--good-soft); color: var(--good); }
ol.steps li:last-child { border-bottom: 0; }
ol.steps .shot { margin-top: .5rem; display: block; width: fit-content; }
.panel h3 { margin-top: 1.1rem; }
.panel > h3:first-child, .panel .card-head + h3 { margin-top: 0; }
ol.steps .shot img { max-height: 11rem; max-width: 100%; width: auto; border: 1px solid var(--line); border-radius: 6px; display: block; }
ol.steps .shot:hover img { border-color: var(--accent); }
.kv { display: grid; grid-template-columns: 9rem 1fr; gap: .5rem 1rem; margin: 0; }
.kv dt { color: var(--ink-3); }
.kv dd { margin: 0; }
.ea { display: grid; grid-template-columns: 1fr 1fr; gap: 1rem; }
.ea > div { border: 1px solid var(--line); border-radius: 6px; padding: .8rem 1rem; }
.ea > div.bad { border-color: var(--bad-line); background: var(--bad-soft); }
.ea b { display: block; font-size: .78rem; text-transform: uppercase; letter-spacing: .05em; color: var(--ink-3); margin-bottom: .3rem; }
.types { display: grid; grid-template-columns: repeat(auto-fit, minmax(13rem, 1fr)); gap: .8rem; margin: 1rem 0; }
.type { border: 1px solid var(--line); border-radius: var(--radius); padding: 1rem 1.1rem; background: var(--surface); color: var(--ink); display: grid; gap: .3rem; }
a.type:hover { border-color: var(--accent); text-decoration: none; }
.type.off { background: transparent; color: var(--ink-3); }
.type b { font-size: 1rem; }
.type svg { width: 1.4rem; height: 1.4rem; stroke: currentColor; fill: none; stroke-width: 1.7; stroke-linecap: round; stroke-linejoin: round; margin-bottom: .3rem; }

/* older parts of the hub */
ul.summary { background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius); padding: .9rem 1.2rem .9rem 2.2rem; margin: .4rem 0; }
ul.summary li { margin: .35rem 0; }
span.refs { color: var(--ink-3); font-size: .82rem; white-space: nowrap; }
span.num { color: var(--ink-3); font-weight: 600; font-size: .9rem; }
.solo-head { display: flex; justify-content: space-between; align-items: center; gap: 1rem; flex-wrap: wrap; margin-bottom: 1.2rem; }
.solo-head .brand { margin: 0; }
nav.visitor { display: flex; gap: 1.2rem; font-weight: 550; }
.lead { font-size: 1.05rem; color: var(--ink-2); margin: 0 0 1.4rem; max-width: 46rem; }
form.check { display: grid; gap: .2rem; background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius); padding: 1.2rem 1.4rem; }
form.check .devices { display: flex; gap: 1.2rem; flex-wrap: wrap; }
form.check .devices label { display: flex; gap: .4rem; align-items: center; margin: .2rem 0; font-weight: 400; }
main.solo form.check button, main form.check button { width: auto; justify-self: start; padding: .6rem 1.4rem; margin-top: 1rem; }
.facts { display: grid; grid-template-columns: repeat(auto-fit, minmax(16rem, 1fr)); gap: 1rem; margin: 1.6rem 0 0; }
.facts section { background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius); padding: 1rem 1.2rem; }
.facts ul { margin: .4rem 0 0; padding-left: 1.1rem; color: var(--ink-2); }
.facts li { margin: .25rem 0; }
section.issue { border: 1px solid var(--line); border-left: 3px solid var(--line-2); border-radius: 6px; padding: .9rem 1.1rem; margin: .8rem 0; background: var(--surface); }
section.issue.critical, section.issue.high { border-left-color: var(--bad); }
section.issue.medium { border-left-color: var(--warn); }
section.issue h3 { text-transform: none; letter-spacing: 0; font-size: 1rem; color: var(--ink); margin: 0 0 .3rem; display: flex; gap: .6rem; align-items: center; flex-wrap: wrap; }
section.issue p { margin: .3rem 0; }
.fix { background: var(--gray-soft); border-radius: 6px; padding: .6rem .9rem; margin-top: .6rem; }
.fix b { color: var(--ink); }
.shots { display: flex; gap: 1rem; flex-wrap: wrap; align-items: flex-start; }
.shots figure { margin: 0; background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius); padding: .5rem; }
.shots img { display: block; max-height: 22rem; max-width: 100%; border-radius: 4px; }
.shots figcaption { color: var(--ink-3); font-size: .85rem; text-align: center; margin-top: .3rem; }
.waiting { text-align: center; padding: 2rem 0; color: var(--ink-2); }
svg.spin { width: 2.6rem; height: 2.6rem; }
.spin-arc { fill: none; stroke: var(--accent); stroke-width: 4; stroke-linecap: round; transform-origin: 25px 25px; animation: turn 1s linear infinite; }
@keyframes turn { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .spin-arc { animation: none; } }

@media (max-width: 900px) {
  .live-grid { grid-template-columns: 1fr; }
  .ea { grid-template-columns: 1fr; }
}
@media (max-width: 760px) {
  .top-in { padding: 0 1rem; gap: .8rem; height: auto; min-height: 3.5rem; flex-wrap: wrap; padding-top: .5rem; padding-bottom: .5rem; }
  nav.tabs { order: 3; flex-basis: 100%; }
  main.wrap { padding: 1.2rem 1rem 3rem; }
  body.plain { padding: .6rem; }
  main.solo.wide { padding: 1.3rem 1.1rem; }
  .kv { grid-template-columns: 1fr; gap: .1rem; }
  .kv dd { margin-bottom: .5rem; }
  ul.checks li { grid-template-columns: 3.2rem 1fr; }
  ul.checks small { grid-column: 2; }
  .sheet-tools input[type=text] { width: 100%; }
  .stat b { font-size: 1.35rem; }
}
"""

MANIFEST = """\
{
  "name": "QA Bot",
  "short_name": "QA Bot",
  "start_url": "/",
  "display": "standalone",
  "background_color": "#f7f8fa",
  "theme_color": "#101828",
  "icons": [{"src": "/static/icon.svg", "sizes": "any", "type": "image/svg+xml"}]
}
"""

ICON = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#101828"/>'
    '<path d="M16 34l10 10 22-24" fill="none" stroke="#fff" stroke-width="7" stroke-linecap="round" stroke-linejoin="round"/>'
    "</svg>"
)
