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
TAB_ICONS = {"/": "folder", "/bugs": "bug", "/new": "audit", "/dashboard": "code", "/machines": "lab"}
CODE_TABS = (("Overview", "/dashboard"), ("Runs", "/runs"), ("Review", "/review"), ("Ask", "/ask"), ("Status", "/status"))
_VOID = frozenset({"input", "br", "meta", "link", "hr", "img", "source"})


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
        from qa.studio.icons import icon  # here: the studio's icons need this module first

        tabs = [el("a", icon(TAB_ICONS[path]), name, href=path, class_="tab on" if path == section else "tab") for name, path in TABS]
        logout = form("/logout", csrf, el("button", icon("logout"), "Log out", type="submit", class_="quiet"), class_="logout")
        new = el("a", icon("plus"), "New test", href="/test/new", class_="btn primary")
        brand = el("a", logo(), el("span", TITLE), href="/", class_="brand")
        top = el("header", el("div", brand, el("nav", *tabs, class_="tabs", aria_label="Main"), el("div", new, logout, class_="top-end"), class_="top-in"), class_="top")
        bar = [("Projects", "/", "folder", ""), ("Bugs", "/bugs", "bug", ""), ("New", "/test/new", "plus", "new"),
               ("Audit", "/new", "audit", ""), ("Code", "/dashboard", "code", "")]
        tabbar = el("nav", *[el("a", icon(ic), el("span", name), href=path, class_=extra or ("on" if path == section else ""))
                             for name, path, ic, extra in bar], class_="tabbar", aria_label="Main")
        sub = Safe("")
        if section == "/dashboard":
            sub = el("nav", *[el("a", name, href=path, class_="on" if path == active else "") for name, path in CODE_TABS], class_="sub")
        warn = el("p", "Stopped by you: no new code run is started. Turn it on again on the Status page.", class_="warn") if stopped else Safe("")
        heading = head if head is not None else el("div", el("div", el("h1", title)), class_="page-head")
        content = el("main", heading, sub, warn, body, class_="wrap")
        document = "<!doctype html>" + el("html", page_head, el("body", top, content, tabbar, class_="app"), lang="en")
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
    """The mark of QA Bot: a check in a ring, on a blue square."""
    return el(
        "svg",
        Safe('<defs><linearGradient id="qa-logo" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#56ccf2"/>'
             '<stop offset="1" stop-color="#2f80ed"/></linearGradient></defs>'),
        el("rect", x="1", y="1", width="30", height="30", rx="10", class_="logo-box"),
        el("circle", cx="16", cy="16", r="8.6", class_="logo-ring"),
        el("path", d="m11.6 16.3 3.1 3.1 5.8-6.4", class_="logo-mark"),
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
  --bg-1: #f5faff; --bg-2: #e6f1ff; --card: rgba(255, 255, 255, .9); --inset: #f4f9ff;
  --line: #dbeafb; --line-2: #c7ddf4;
  --ink: #0f2a47; --ink-2: #4f6888; --ink-3: #7f95b0;
  --blue: #2f80ed; --blue-600: #2370dc; --blue-700: #1b5fbf; --blue-50: #eef5ff; --blue-100: #dcebff; --blue-200: #bcd8fb; --sky: #56ccf2;
  --good: #0ca30c; --good-ink: #006300; --good-50: #e6f6e6; --good-line: #bfe5bf;
  --bad: #d03b3b; --bad-ink: #a32a2a; --bad-50: #fdecec; --bad-line: #f3c4c4;
  --warn: #ec835a; --warn-ink: #9a4320; --warn-50: #fdf0ea; --warn-line: #f6cdb9;
  --gray: #94a3b8; --gray-ink: #55657a; --gray-50: #eef2f7;
  --r-xl: 22px; --r: 14px;
  --sh-1: 0 1px 2px rgba(15, 42, 71, .04), 0 8px 24px rgba(15, 42, 71, .06);
  --sh-2: 0 2px 8px rgba(15, 42, 71, .06), 0 18px 40px rgba(35, 112, 220, .13);
  --font: "Segoe UI Variable Text", "Segoe UI", system-ui, -apple-system, Roboto, "Helvetica Neue", Arial, sans-serif;
  --display: "Segoe UI Variable Display", "Segoe UI", system-ui, -apple-system, Roboto, "Helvetica Neue", Arial, sans-serif;
  --mono: "Cascadia Mono", Consolas, ui-monospace, monospace;
  --ease: cubic-bezier(.2, .8, .2, 1);
}
*, *::before, *::after { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body { margin: 0; min-height: 100vh; font: 15px/1.55 var(--font); color: var(--ink); -webkit-font-smoothing: antialiased;
  background: radial-gradient(900px 420px at 0% 0%, #dcecff 0%, rgba(220, 236, 255, 0) 70%),
              radial-gradient(800px 420px at 100% 10%, #dff6fd 0%, rgba(223, 246, 253, 0) 65%),
              linear-gradient(180deg, var(--bg-1), var(--bg-2)); background-color: var(--bg-2); background-repeat: no-repeat; }
a { color: var(--blue-700); text-decoration: none; }
a:hover { text-decoration: underline; }
h1, h2, h3 { font-family: var(--display); margin: 0; letter-spacing: -.02em; line-height: 1.2; }
h1 { font-size: clamp(26px, 3vw, 34px); font-weight: 750; }
h2 { font-size: 18px; font-weight: 700; }
h3 { font-size: 12px; font-weight: 700; margin: 0 0 .7rem; color: var(--ink-3); text-transform: uppercase; letter-spacing: .07em; }
code, .mono { font-family: var(--mono); font-size: .86em; }
:focus-visible { outline: 3px solid rgba(47, 128, 237, .45); outline-offset: 2px; border-radius: 8px; }
[hidden] { display: none !important; }
svg.ic { width: 18px; height: 18px; flex: none; fill: none; stroke: currentColor; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; display: inline-block; vertical-align: middle; }
.muted { color: var(--ink-2); }
.faint { color: var(--ink-3); }
p.small, .small { font-size: 13px; color: var(--ink-3); }
p.small { margin: .25rem 0 0; }
.hint { color: var(--ink-3); font-size: 13.5px; margin: .35rem 0 0; }
@keyframes rise { from { opacity: 0; transform: translateY(8px); } }
@media (prefers-reduced-motion: no-preference) { main.wrap > * { animation: rise .45s var(--ease) both; } main.wrap > *:nth-child(2) { animation-delay: .05s; } main.wrap > *:nth-child(3) { animation-delay: .1s; } main.wrap > *:nth-child(4) { animation-delay: .15s; } }

/* the frame */
header.top { position: sticky; top: 0; z-index: 20; height: 64px; background: rgba(255, 255, 255, .78);
  -webkit-backdrop-filter: saturate(1.4) blur(12px); backdrop-filter: saturate(1.4) blur(12px); border-bottom: 1px solid rgba(199, 221, 244, .7); }
.top-in { max-width: 1200px; height: 100%; margin: 0 auto; padding: 0 24px; display: flex; align-items: center; gap: 18px; }
.brand { display: flex; align-items: center; gap: 10px; font-weight: 750; font-size: 17px; color: var(--ink); white-space: nowrap; letter-spacing: -.01em; }
.brand:hover { text-decoration: none; }
svg.logo { width: 32px; height: 32px; flex: none; }
.logo-box { fill: url(#qa-logo); }
.logo-ring { fill: none; stroke: #fff; stroke-opacity: .45; stroke-width: 2; }
.logo-mark { fill: none; stroke: #fff; stroke-width: 2.6; stroke-linecap: round; stroke-linejoin: round; }
nav.tabs { display: flex; gap: 4px; margin-left: 8px; overflow-x: auto; scrollbar-width: none; min-width: 0; }
a.tab { display: flex; align-items: center; gap: 7px; height: 38px; padding: 0 13px; border-radius: 999px; color: var(--ink-2); font-weight: 600; font-size: 14px; white-space: nowrap; transition: background .15s, color .15s; }
a.tab:hover { background: var(--blue-50); color: var(--ink); text-decoration: none; }
a.tab.on { background: #fff; color: var(--blue-700); box-shadow: var(--sh-1); }
.top-end { margin-left: auto; display: flex; align-items: center; gap: 8px; }
form.logout { margin: 0; }
nav.tabbar { display: none; }
nav.sub { display: flex; gap: 4px; margin: -6px 0 22px; padding: 4px; background: var(--blue-50); border-radius: 12px; width: fit-content; max-width: 100%; overflow-x: auto; }
nav.sub a { padding: 6px 13px; color: var(--ink-2); border-radius: 9px; font-weight: 600; font-size: 13.5px; white-space: nowrap; }
nav.sub a.on { background: #fff; color: var(--blue-700); box-shadow: 0 1px 3px rgba(15, 42, 71, .1); }
nav.sub a:hover { text-decoration: none; color: var(--ink); }
main.wrap { max-width: 1200px; margin: 0 auto; padding: 28px 24px 64px; }
.page-head { display: flex; justify-content: space-between; align-items: flex-end; gap: 16px; flex-wrap: wrap; margin-bottom: 22px; }
.page-head p { margin: 6px 0 0; color: var(--ink-2); }
.page-head .back { display: inline-flex; align-items: center; gap: 6px; font-size: 13.5px; margin-bottom: 6px; }
.page-head .back .ic { width: 15px; height: 15px; }
.actions-row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
body.plain { display: grid; place-items: center; min-height: 100vh; padding: 16px; }
main.solo { background: var(--card); border: 1px solid var(--line); border-radius: var(--r-xl); padding: 32px; width: 100%; max-width: 400px; box-shadow: var(--sh-2); animation: rise .5s var(--ease) both; }
main.solo .brand { margin-bottom: 22px; font-size: 19px; }
main.solo .brand .logo { width: 40px; height: 40px; }
main.solo h1 { margin-bottom: 8px; font-size: 24px; }
main.solo.wide { max-width: 1040px; padding: 32px 36px; }
body.plain.top { place-items: start center; padding-top: 40px; padding-bottom: 40px; }
@media (prefers-reduced-motion: no-preference) {
  main.solo .logo-mark { stroke-dasharray: 22; stroke-dashoffset: 22; animation: draw .6s .25s var(--ease) forwards; }
}
@keyframes draw { to { stroke-dashoffset: 0; } }
@media (prefers-reduced-motion: reduce) { main.wrap > *, main.solo { animation: none !important; } }

/* buttons and fields */
button, .btn { font: inherit; font-weight: 650; font-size: 14px; height: 40px; padding: 0 16px; border-radius: 12px; border: 1px solid var(--line-2);
  background: #fff; color: var(--ink); cursor: pointer; display: inline-flex; align-items: center; justify-content: center; gap: 7px; white-space: nowrap;
  transition: transform .15s var(--ease), box-shadow .15s var(--ease), background .15s, border-color .15s; }
button:hover, .btn:hover { border-color: var(--blue-200); background: var(--blue-50); text-decoration: none; }
button:active, .btn:active { transform: scale(.98); }
button.primary, .btn.primary, form.check button, main.solo button { color: #fff; border-color: transparent;
  background: linear-gradient(135deg, #4a96ff 0%, #2f80ed 55%, #2370dc 100%); box-shadow: 0 6px 16px rgba(47, 128, 237, .3), inset 0 1px 0 rgba(255, 255, 255, .22); }
button.primary:hover, .btn.primary:hover, form.check button:hover, main.solo button:hover { transform: translateY(-1px); box-shadow: 0 9px 22px rgba(47, 128, 237, .4); background: linear-gradient(135deg, #4a96ff 0%, #2f80ed 55%, #2370dc 100%); }
button.soft, .btn.soft { background: var(--blue-50); color: var(--blue-700); border-color: transparent; }
button.soft:hover, .btn.soft:hover { background: var(--blue-100); }
button.quiet, .btn.quiet { background: transparent; border-color: transparent; color: var(--ink-2); }
button.quiet:hover, .btn.quiet:hover { background: var(--blue-50); }
button.danger, .btn.danger { background: var(--bad-50); color: var(--bad-ink); border-color: transparent; }
button.danger:hover, .btn.danger:hover { background: #fadcdc; border-color: transparent; }
.btn.small, button.small { height: 32px; padding: 0 11px; font-size: 13px; border-radius: 10px; }
button[disabled] { opacity: .5; pointer-events: none; }
main.solo button { width: 100%; height: 46px; margin-top: 18px; font-size: 15px; }
label { display: block; margin: 16px 0 6px; color: var(--ink-2); font-size: 13.5px; font-weight: 650; }
label.check { display: flex; gap: 10px; align-items: flex-start; font-weight: 400; color: var(--ink-2); font-size: 14.5px; cursor: pointer; }
label.check input { margin-top: 3px; width: 18px; height: 18px; accent-color: var(--blue); flex: none; }
input[type=text], input[type=password], input[type=url], input[type=email], select, textarea { font: inherit; height: 44px; padding: 0 14px; width: 100%;
  border: 1px solid var(--line-2); border-radius: 12px; background: #fff; color: var(--ink); transition: border-color .15s, box-shadow .15s; }
textarea { height: auto; min-height: 110px; padding: 11px 14px; resize: vertical; line-height: 1.6; }
input:focus, select:focus, textarea:focus { outline: none; border-color: var(--blue); box-shadow: 0 0 0 4px rgba(47, 128, 237, .14); }
form { margin: .5rem 0; }
form.run, form.inline { margin: 0; display: inline; }
form.row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 12px 0 0; }
form.row select { width: auto; }
.field-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 0 16px; }
.device-picks { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 10px; margin: 0 0 14px; }
.device-picks label.check { margin: 0; padding: 13px 14px; border: 1px solid var(--line-2); border-radius: 14px; background: #fff; align-items: center; color: var(--ink); }
.device-picks label.check:has(input:checked) { border-color: #9cc7fb; background: var(--blue-50); }
.device-picks svg.ic { width: 18px; height: 18px; color: var(--blue-700); }
label.check.consent { padding: 14px 16px; border-radius: 14px; background: #f7fbff; border: 1px solid var(--line); }

/* cards */
section.card, section.item, .panel { position: relative; background: var(--card); border: 1px solid rgba(219, 234, 251, .95); border-radius: var(--r-xl);
  box-shadow: var(--sh-1); padding: 22px; margin: 0 0 20px; min-width: 0; }
.panel h3 { margin-top: 18px; }
.panel > h3:first-child, .card-head + h3 { margin-top: 0; }
.card-head { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 14px; }
.card-head h2 { display: flex; gap: 10px; align-items: center; }
.grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 20px; margin-bottom: 20px; }
.grid-2 > .panel, .grid-2 > section.card { margin: 0; }
.icon-tile { width: 42px; height: 42px; border-radius: 13px; display: inline-grid; place-items: center; background: var(--blue-50); color: var(--blue-700); flex: none; }
.icon-tile svg.ic { width: 21px; height: 21px; }
.icon-tile.good { background: var(--good-50); color: var(--good-ink); }
.icon-tile.bad { background: var(--bad-50); color: var(--bad-ink); }
.icon-tile.off { background: var(--gray-50); color: var(--gray-ink); }
p.warn, p.note, p.info { padding: 11px 14px; border-radius: 12px; margin: 0 0 18px; border: 1px solid; }
p.warn { background: var(--bad-50); border-color: var(--bad-line); color: var(--bad-ink); }
p.note { background: var(--good-50); border-color: var(--good-line); color: var(--good-ink); }
p.info { background: var(--blue-50); border-color: var(--blue-100); color: var(--blue-700); }
pre { white-space: pre-wrap; overflow-wrap: anywhere; background: var(--inset); border: 1px solid var(--line); padding: 12px 14px; border-radius: 12px; margin: 8px 0; font-size: 13px; font-family: var(--mono); }
.empty { text-align: center; padding: 34px 20px; }
.empty h2 { margin-bottom: 8px; font-size: 20px; }
.empty p { max-width: 560px; margin: 0 auto; color: var(--ink-2); }
.empty .actions-row { justify-content: center; margin-top: 18px; }

/* home */
.hero { display: flex; align-items: flex-end; justify-content: space-between; gap: 24px; flex-wrap: wrap; margin: 6px 0 24px; }
.hero h1 { font-size: clamp(28px, 3.6vw, 40px); }
.hero .lead { font-size: 16.5px; color: var(--ink-2); max-width: 620px; margin: 10px 0 0; }
.hero-stats { display: flex; gap: 10px; flex-wrap: wrap; }
.hero-stats > a { min-width: 128px; padding: 12px 16px; border-radius: 16px; background: rgba(255, 255, 255, .75); border: 1px solid var(--line); color: var(--ink); }
.hero-stats > a:hover { text-decoration: none; border-color: #bcd8f8; background: #fff; }
.title-row { display: flex; align-items: center; gap: 14px; }
.title-row h1 { margin: 0; }
.scroll-x { overflow-x: auto; }
.hero-stats b { display: block; font-size: 24px; font-weight: 750; letter-spacing: -.02em; }
.hero-stats span { font-size: 13px; color: var(--ink-2); }
.types { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 18px; margin: 0 0 24px; }
.type { display: grid; gap: 8px; align-content: start; padding: 14px 14px 18px; background: var(--card); border: 1px solid rgba(219, 234, 251, .95);
  border-radius: var(--r-xl); box-shadow: var(--sh-1); color: var(--ink); transition: transform .25s var(--ease), box-shadow .25s var(--ease), border-color .25s; }
a.type:hover { transform: translateY(-3px); box-shadow: var(--sh-2); border-color: var(--blue-200); text-decoration: none; }
.type.off { opacity: .78; }
.type b { font-size: 17px; }
.type .row { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.type p { margin: 0; font-size: 13.5px; color: var(--ink-2); min-height: 40px; }
.type .go { display: inline-flex; align-items: center; gap: 6px; color: var(--blue-700); font-weight: 700; font-size: 13.5px; }
.type .go svg.ic { width: 16px; height: 16px; transition: transform .2s var(--ease); }
a.type:hover .go svg.ic { transform: translateX(3px); }
.art { height: 128px; border-radius: 16px; overflow: hidden; background: linear-gradient(160deg, #f1f7ff 0%, #dcecff 100%); }
.art svg { width: 100%; height: 100%; display: block; }
.art .frame, .art .pane { fill: #fff; stroke: #c4dbf4; stroke-width: 1.5; }
.art .sep { stroke: #dbe8f7; stroke-width: 1.5; }
.art .d { fill: #d5e2f1; }
.art .bar { fill: #eaf2fc; }
.art .pic, .art .tile { fill: #d7e8fd; }
.art .ln { fill: #e3edf9; }
.art .cta { fill: var(--blue); }
.art .base { fill: #d6e4f4; }
.type.off .art .cta { fill: #b6c6d8; }
.art .badge circle { fill: var(--good); }
.art .badge path { fill: none; stroke: #fff; stroke-width: 2.6; stroke-linecap: round; stroke-linejoin: round; }
.art .badge { opacity: 0; transition: opacity .25s; }
a.type:hover .art .badge { opacity: 1; }
.proj-list { display: grid; gap: 4px; }
.proj { display: flex; align-items: center; gap: 14px; padding: 12px; border-radius: 16px; color: var(--ink); transition: background .15s; }
.proj:hover { background: var(--blue-50); text-decoration: none; }
.proj .grow { flex: 1; min-width: 0; }
.proj .grow b { display: block; }
.proj progress { margin-top: 8px; }
.proj-end { display: grid; justify-items: end; gap: 6px; font-weight: 700; font-size: 17px; }

/* numbers */
.stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 14px; margin-bottom: 20px; }
.stat { background: var(--card); border: 1px solid rgba(219, 234, 251, .95); border-radius: 18px; padding: 14px 18px; box-shadow: var(--sh-1); }
.stat b { display: block; font-size: 28px; font-weight: 750; line-height: 1.15; letter-spacing: -.02em; }
.stat span { color: var(--ink-2); font-size: 13px; }
.stat.good b { color: var(--good-ink); }
.stat.bad b { color: var(--bad); }
.stat.warn b { color: var(--warn-ink); }
.stat.verdict.bad { background: linear-gradient(160deg, #fff, #fff4f4); border-color: var(--bad-line); }
.stat.verdict.good { background: linear-gradient(160deg, #fff, #f2fbf2); border-color: var(--good-line); }
progress { appearance: none; -webkit-appearance: none; width: 100%; height: 8px; border: 0; border-radius: 99px; background: var(--blue-100); overflow: hidden; display: block; }
progress::-webkit-progress-bar { background: var(--blue-100); border-radius: 99px; }
progress::-webkit-progress-value { background: linear-gradient(90deg, #4a96ff, var(--blue)); border-radius: 99px; transition: width .5s var(--ease); }
progress::-moz-progress-bar { background: var(--blue); border-radius: 99px; }
.overview { display: flex; gap: 2rem; align-items: center; flex-wrap: wrap; margin: 1rem 0; }
.rings { display: flex; gap: 1.4rem; }
.ring-box { display: grid; justify-items: center; gap: .3rem; color: var(--ink-3); font-size: .85rem; }
svg.ring { width: 5.6rem; height: 5.6rem; }
.ring-back { fill: none; stroke: var(--blue-100); stroke-width: 7; }
.ring-front { fill: none; stroke: var(--blue); stroke-width: 7; stroke-linecap: round; }
.ring-front.good { stroke: var(--good); }
.ring-front.bad { stroke: var(--bad); }
.ring-text { font-size: 16px; font-weight: 700; text-anchor: middle; fill: var(--ink); }
.tiles { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: .6rem; flex: 1; min-width: 16rem; }
.tile { background: var(--inset); border-radius: 12px; padding: .65rem .85rem; }
.tile b { display: block; font-size: 1.3rem; font-weight: 700; line-height: 1.2; }
.tile span { color: var(--ink-3); font-size: .85rem; }
.tile.good b { color: var(--good-ink); }
.tile.bad b { color: var(--bad); }
.tile.warn b { color: var(--warn-ink); }
.two { display: grid; grid-template-columns: repeat(auto-fit, minmax(18rem, 1fr)); gap: 1.6rem; border-top: 1px solid var(--line); padding-top: 1.2rem; }
ul.kinds, ul.checks { list-style: none; padding: 0; margin: 0; display: grid; gap: .55rem; }
ul.kinds li { display: grid; grid-template-columns: 9rem 1fr 2rem; align-items: center; gap: .7rem; }
ul.kinds b { text-align: right; }
svg.bar { width: 100%; height: .45rem; display: block; }
.bar-back { fill: var(--blue-100); }
.bar-front { fill: var(--blue); }
.bar-front.bad { fill: var(--bad); }
.bar-front.warn { fill: var(--warn); }
ul.checks li { display: grid; grid-template-columns: 3.2rem 9rem 1fr; align-items: baseline; gap: .5rem; }
ul.checks strong { font-weight: 650; }
ul.checks small { color: var(--ink-3); }
p.actions { display: flex; gap: 1.2rem; flex-wrap: wrap; margin: 1.2rem 0 0; font-weight: 600; }

/* chips for states */
.pill { display: inline-flex; align-items: center; gap: 6px; height: 25px; padding: 0 10px; border-radius: 999px; font-size: 12.5px; font-weight: 650;
  background: var(--gray-50); color: var(--gray-ink); white-space: nowrap; vertical-align: middle; }
.pill::before { content: ""; width: 7px; height: 7px; border-radius: 50%; background: currentColor; opacity: .85; }
.pill.plain::before { display: none; }
.pill.good, .pill.passed, .pill.closed, .pill.ready, .pill.done { background: var(--good-50); color: var(--good-ink); }
.pill.bad, .pill.failed, .pill.critical, .pill.high, .pill.new { background: var(--bad-50); color: var(--bad-ink); }
.pill.medium, .pill.warn, .pill.confirmed, .pill.stopped { background: var(--warn-50); color: var(--warn-ink); }
.pill.running, .pill.exploring, .pill.planning, .pill.queued, .pill.retest, .pill.fixed, .pill.info { background: var(--blue-50); color: var(--blue-700); }
.pill.low, .pill.unknown, .pill.off, .pill.skipped, .pill.blocked, .pill.waiting { background: var(--gray-50); color: var(--gray-ink); }
.pill.live { background: var(--bad-50); color: var(--bad-ink); letter-spacing: .05em; }
@media (prefers-reduced-motion: no-preference) { .pill.live::before, .pill.running::before { animation: blink 1.4s ease-in-out infinite; } }
@keyframes blink { 50% { opacity: .25; } }

/* tables */
.table-box { background: var(--card); border: 1px solid rgba(219, 234, 251, .95); border-radius: var(--r-xl); box-shadow: var(--sh-1); overflow: auto; margin: 0 0 20px; }
table { border-collapse: collapse; width: 100%; margin: 0; }
section.card table, .panel table { border: 0; }
main > table, .facts table { background: #fff; border: 1px solid var(--line); border-radius: var(--r); margin: .6rem 0 1.2rem; }
th, td { text-align: left; padding: 11px 14px; border-bottom: 1px solid var(--line); vertical-align: top; }
th { color: var(--ink-3); font-weight: 700; font-size: 11.5px; text-transform: uppercase; letter-spacing: .06em; white-space: nowrap; background: rgba(244, 249, 255, .7); }
tr:last-child td { border-bottom: 0; }
tbody tr { transition: background .12s; }
tbody tr:hover td { background: rgba(238, 245, 255, .7); }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
td.new { font-weight: 700; color: var(--bad); }
td .sub { display: block; color: var(--ink-3); font-size: 13px; margin-top: 2px; }
.code { font-family: var(--mono); font-size: 12.5px; font-weight: 600; color: var(--blue-700); white-space: nowrap; }

/* the test case sheet, like Excel */
.sheet-tools { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; margin-bottom: 12px; }
.sheet-tools input[type=text] { width: 260px; height: 40px; }
.sheet-tools select { width: auto; min-width: 170px; height: 40px; }
.sheet-box { background: #fff; border: 1px solid var(--line-2); border-radius: 16px; overflow: auto; max-height: 72vh; box-shadow: var(--sh-1); }
table.sheet { font-size: 13.5px; border-collapse: separate; border-spacing: 0; min-width: 1060px; }
table.sheet th, table.sheet td { border-bottom: 1px solid #e7eef8; border-right: 1px solid #e7eef8; padding: 9px 11px; vertical-align: middle; background: #fff; }
table.sheet thead th { position: sticky; z-index: 2; text-transform: none; letter-spacing: 0; font-size: 12.5px; color: var(--ink-2); background: #f6faff; }
table.sheet thead tr.letters th { top: 0; height: 24px; padding: 2px; font-size: 11px; color: var(--ink-3); text-align: center; background: #eef5ff; font-weight: 600; }
table.sheet thead tr.heads th { top: 24px; }
table.sheet td.rn, table.sheet th.rn { position: sticky; left: 0; z-index: 1; width: 44px; min-width: 44px; text-align: center; color: var(--ink-3); font-size: 12px; background: #f6faff; }
table.sheet thead th.rn { z-index: 3; }
table.sheet tbody tr:hover td { background: #f8fbff; }
table.sheet tbody tr:hover td.rn { background: #eef5ff; }
table.sheet td[data-edit] { cursor: text; }
table.sheet td.sel { box-shadow: inset 0 0 0 2px var(--blue); }
table.sheet td[contenteditable=true] { box-shadow: inset 0 0 0 2px var(--blue); background: #fff; outline: none; }
table.sheet tr.off td { color: var(--ink-3); text-decoration: line-through; }
table.sheet tr.off td.rn, table.sheet tr.off td:last-child { text-decoration: none; }
table.sheet tr[hidden] { display: none; }
table.sheet td:nth-child(4) { min-width: 220px; }
table.sheet td:nth-child(7) { min-width: 260px; color: var(--ink-2); }
table.sheet td:nth-child(8) { min-width: 150px; max-width: 230px; font-size: 12.5px; color: var(--ink-3); }
table.sheet td:nth-child(5), table.sheet td:nth-child(6) { white-space: nowrap; }
table.sheet td[data-edit=priority] { text-transform: capitalize; }
.kind { font-size: 12px; font-weight: 650; padding: 3px 8px; border-radius: 7px; background: var(--blue-50); color: var(--blue-700); white-space: nowrap; }
.kind.negative { background: #f3effe; color: #5a46c9; }
.kind.boundary { background: #e8f8fe; color: #0b6f8f; }
.kind.layout, .kind.speed, .kind.access { background: var(--gray-50); color: var(--gray-ink); }
.src { font-size: 11px; font-weight: 700; color: #5a46c9; background: #f3effe; border-radius: 6px; padding: 1px 6px; margin-left: 6px; vertical-align: 1px; }

/* the live run */
.live-grid { display: grid; grid-template-columns: minmax(0, 1.1fr) minmax(0, 1fr); gap: 20px; align-items: start; }
.stage { background: radial-gradient(420px 300px at 50% 35%, #fff 0%, #ebf4ff 60%, #dfedff 100%); display: grid; justify-items: center; gap: 14px; }
.device { margin: 0 auto; max-width: 100%; }
.device .screen { position: relative; overflow: hidden; background: #fff; display: grid; place-items: start center; }
.device .screen img { display: block; width: 100%; height: auto; }
.device .screen .faint { padding: 60px 20px; text-align: center; }
.device .chrome, .device .notch { display: none; }
.device.phone { width: 292px; border-radius: 42px; padding: 11px; background: linear-gradient(145deg, #23446d, #0f2a47); box-shadow: 0 24px 50px rgba(15, 42, 71, .26); position: relative; }
.device.phone .screen { height: 560px; border-radius: 32px; overflow-y: hidden; }
.device.phone .notch { display: block; position: absolute; top: 19px; left: 50%; transform: translateX(-50%); width: 84px; height: 20px; border-radius: 99px; background: #0b1f36; z-index: 2; }
.device.tablet { width: 420px; border-radius: 30px; padding: 14px; background: linear-gradient(145deg, #23446d, #0f2a47); box-shadow: 0 24px 50px rgba(15, 42, 71, .26); }
.device.tablet .screen { height: 560px; border-radius: 16px; }
.device.desktop { width: 100%; border-radius: 14px; background: #fff; border: 1px solid var(--line-2); box-shadow: 0 24px 50px rgba(15, 42, 71, .16); overflow: hidden; }
.device.desktop .chrome { display: flex; height: 34px; align-items: center; gap: 7px; padding: 0 12px; background: #f3f7fc; border-bottom: 1px solid var(--line); }
.device.desktop .chrome i { width: 9px; height: 9px; border-radius: 50%; background: #d5e0ec; }
.device.desktop .chrome span { margin-left: 8px; font-size: 11.5px; color: var(--ink-3); overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.device.desktop .screen { max-height: 460px; }
.now-line { font-size: 13.5px; color: var(--ink-2); text-align: center; min-height: 20px; }
.counts { display: flex; gap: 8px; flex-wrap: wrap; margin: 12px 0 4px; }
ol.feed { list-style: none; padding: 0; margin: 0; display: grid; gap: 8px; max-height: 420px; overflow: auto; font-size: 14px; }
ol.feed li { display: grid; grid-template-columns: 30px 1fr auto; gap: 10px; align-items: start; }
ol.feed .bubble { width: 30px; height: 30px; border-radius: 10px; display: grid; place-items: center; background: var(--blue-50); color: var(--blue-700); }
ol.feed .bubble svg.ic { width: 15px; height: 15px; }
ol.feed li span { padding-top: 5px; }
ol.feed time { color: var(--ink-3); font-family: var(--mono); font-size: 11.5px; padding-top: 7px; }
ol.feed li.bug .bubble, ol.feed li.fail .bubble { background: var(--bad-50); color: var(--bad-ink); }
ol.feed li.bug span, ol.feed li.fail span { color: var(--bad-ink); font-weight: 600; }
ol.feed li.pass .bubble, ol.feed li.done .bubble, ol.feed li.ready .bubble { background: var(--good-50); color: var(--good-ink); }
ol.feed li.plan .bubble, ol.feed li.flaky .bubble { background: #f3effe; color: #5a46c9; }
@media (prefers-reduced-motion: no-preference) { ol.feed li { animation: rise .35s var(--ease) both; } }

/* steps with pictures */
ol.steps { list-style: none; padding: 0; margin: 0; counter-reset: s; display: grid; gap: 10px; }
ol.steps li { counter-increment: s; display: grid; grid-template-columns: 28px 1fr; gap: 10px; padding: 10px 12px; border-radius: 14px; background: var(--inset); }
ol.steps li::before { content: counter(s); width: 26px; height: 26px; border-radius: 50%; background: #fff; border: 1.5px solid var(--line-2); color: var(--ink-2);
  display: grid; place-items: center; font-size: 12px; font-weight: 700; }
ol.steps li.done::before, ol.steps li.passed::before { background: var(--good); border-color: var(--good); color: #fff; }
ol.steps li.failed { background: var(--bad-50); }
ol.steps li.failed::before { background: var(--bad); border-color: var(--bad); color: #fff; }
ol.steps .shot { margin-top: 8px; display: block; width: fit-content; }
ol.steps .shot img { max-height: 170px; max-width: 100%; width: auto; border: 1px solid var(--line-2); border-radius: 10px; display: block; background: #fff; transition: box-shadow .15s; }
ol.steps .shot:hover img { box-shadow: var(--sh-2); border-color: var(--blue-200); }
img.shot-big { display: block; width: 100%; height: auto; border: 1px solid var(--line-2); border-radius: 12px; background: #fff; }
input[type=file] { width: 100%; padding: 14px; border: 1.5px dashed #b9d4f3; border-radius: 14px; background: #f7fbff; font: inherit; color: var(--ink-2); cursor: pointer; }
input[type=file]::file-selector-button { margin-right: 14px; padding: 8px 14px; border: 0; border-radius: 10px; background: var(--blue); color: #fff; font: inherit; font-weight: 650; cursor: pointer; }
.machine p { overflow-wrap: anywhere; }
ol.repro { margin: 0; padding: 0; list-style: none; counter-reset: r; display: grid; gap: 8px; }
ol.repro li { counter-increment: r; display: flex; gap: 10px; align-items: center; padding: 8px 10px; border-radius: 12px; background: var(--inset); font-size: 14px; }
ol.repro li::before { content: counter(r); width: 24px; height: 24px; border-radius: 50%; background: var(--blue); color: #fff; font-size: 12px; font-weight: 700; display: grid; place-items: center; flex: none; }
ol.repro li:last-child::before { background: var(--bad); }
.kv { display: grid; grid-template-columns: 120px 1fr; gap: 10px 14px; margin: 0; font-size: 14px; }
.kv dt { color: var(--ink-3); font-weight: 600; font-size: 13px; }
.kv dd { margin: 0; }
.ea { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 20px; }
.ea > div { border-radius: 16px; padding: 14px 16px; background: var(--good-50); border: 1px solid var(--good-line); }
.ea > div.bad { background: var(--bad-50); border-color: var(--bad-line); }
.ea > div.plain { background: var(--card); border-color: var(--line); }
.ea b { display: block; font-size: 11.5px; text-transform: uppercase; letter-spacing: .07em; color: var(--ink-3); margin-bottom: 4px; }

/* machines */
.machines { display: grid; grid-template-columns: repeat(auto-fill, minmax(250px, 1fr)); gap: 16px; margin-bottom: 20px; }
.machine { display: grid; gap: 8px; align-content: start; margin: 0; }
.machine .row { display: flex; justify-content: space-between; align-items: center; }
.machine p { margin: 0; font-size: 13.5px; color: var(--ink-2); }
.machine.off { background: rgba(255, 255, 255, .6); border-style: dashed; box-shadow: none; }

/* older parts of the hub */
ul.summary { background: #fff; border: 1px solid var(--line); border-left: 4px solid var(--blue); border-radius: 12px; padding: .9rem 1.2rem .9rem 2.2rem; margin: .4rem 0; }
ul.summary li { margin: .35rem 0; }
span.refs { color: var(--ink-3); font-size: .82rem; white-space: nowrap; }
span.num { color: var(--ink-3); font-weight: 600; font-size: .9rem; }
.solo-head { display: flex; justify-content: space-between; align-items: center; gap: 1rem; flex-wrap: wrap; margin-bottom: 1.2rem; }
.solo-head .brand { margin: 0; }
nav.visitor { display: flex; gap: 1.2rem; font-weight: 600; }
.lead { font-size: 1.05rem; color: var(--ink-2); margin: 0 0 1.4rem; max-width: 46rem; }
form.check { display: grid; gap: .2rem; background: var(--inset); border: 1px solid var(--line); border-radius: 18px; padding: 1.2rem 1.4rem; }
form.check .devices { display: flex; gap: 1.2rem; flex-wrap: wrap; }
form.check .devices label { display: flex; gap: .4rem; align-items: center; margin: .2rem 0; font-weight: 400; }
main.solo form.check button, main form.check button { width: auto; justify-self: start; margin-top: 1rem; }
.facts { display: grid; grid-template-columns: repeat(auto-fit, minmax(16rem, 1fr)); gap: 1rem; margin: 1.6rem 0 0; }
.facts section { background: #fff; border: 1px solid var(--line); border-radius: 16px; padding: 1rem 1.2rem; }
.facts ul { margin: .4rem 0 0; padding-left: 1.1rem; color: var(--ink-2); }
.facts li { margin: .25rem 0; }
section.issue { border: 1px solid var(--line); border-left: 4px solid var(--blue); border-radius: 12px; padding: .9rem 1.1rem; margin: .8rem 0; background: #fff; }
section.issue.critical, section.issue.high { border-left-color: var(--bad); }
section.issue.medium { border-left-color: var(--warn); }
section.issue h3 { text-transform: none; letter-spacing: 0; font-size: 1rem; color: var(--ink); margin: 0 0 .3rem; display: flex; gap: .6rem; align-items: center; flex-wrap: wrap; }
section.issue p { margin: .3rem 0; }
.fix { background: var(--inset); border-radius: 10px; padding: .6rem .9rem; margin-top: .6rem; }
.fix b { color: var(--blue-700); }
.shots { display: flex; gap: 1rem; flex-wrap: wrap; align-items: flex-start; }
.shots figure { margin: 0; background: #fff; border: 1px solid var(--line); border-radius: 14px; padding: .5rem; }
.shots img { display: block; max-height: 22rem; max-width: 100%; border-radius: 8px; }
.shots figcaption { color: var(--ink-3); font-size: .85rem; text-align: center; margin-top: .3rem; }
.waiting { text-align: center; padding: 2rem 0; color: var(--ink-2); }
svg.spin { width: 2.6rem; height: 2.6rem; }
.spin-arc { fill: none; stroke: var(--blue); stroke-width: 4; stroke-linecap: round; transform-origin: 25px 25px; animation: turn 1s linear infinite; }
@keyframes turn { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .spin-arc { animation: none; } }

@media (max-width: 1100px) { .types { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 920px) {
  nav.tabs, .top-end .btn.primary { display: none; }
  nav.tabbar { display: grid; grid-template-columns: repeat(5, 1fr); position: fixed; left: 50%; transform: translateX(-50%); bottom: 12px; z-index: 30;
    width: min(560px, calc(100% - 24px)); height: 62px; padding: 6px; border-radius: 22px; background: rgba(255, 255, 255, .92);
    -webkit-backdrop-filter: blur(12px); backdrop-filter: blur(12px); box-shadow: 0 10px 30px rgba(15, 42, 71, .14); border: 1px solid rgba(199, 221, 244, .8); }
  nav.tabbar a { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 2px; font-size: 11px; font-weight: 650; color: var(--ink-3); border-radius: 16px; }
  nav.tabbar a:hover { text-decoration: none; }
  nav.tabbar a.on { color: var(--blue-700); background: var(--blue-50); }
  nav.tabbar a.new { color: #fff; background: linear-gradient(135deg, #4b97ff, #2f80ed); margin: 0 4px; }
  body.app { padding-bottom: 90px; }
  .live-grid { grid-template-columns: 1fr; }
  .ea { grid-template-columns: 1fr; }
}
@media (max-width: 720px) {
  .top-in { padding: 0 16px; }
  main.wrap { padding: 20px 16px 48px; }
  .types { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
  .type { padding: 10px 10px 14px; gap: 6px; }
  .type .art { height: 86px; border-radius: 12px; }
  .type .row { flex-direction: column; align-items: flex-start; gap: 4px; }
  .type b { font-size: 15.5px; }
  .type p, .type .small { display: none; }
  .hero-stats { width: 100%; display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .hero-stats > a { min-width: 0; padding: 10px 12px; }
  .hide-sm { display: none; }
  .title-row .icon-tile { display: none; }
  .grid-2 { grid-template-columns: 1fr; }
  .kv { grid-template-columns: 1fr; gap: 2px; }
  .kv dd { margin-bottom: 8px; }
  ul.checks li { grid-template-columns: 3.2rem 1fr; }
  ul.checks small { grid-column: 2; }
  .sheet-tools input[type=text] { width: 100%; }
  .stat b { font-size: 24px; }
  main.solo.wide { padding: 1.3rem 1.1rem; }
  .device.tablet { width: 100%; }
}

/* ---- the login page: the intro video, then hold Space ---- */
body.intro { min-height: 100vh; display: grid; place-items: center;
  background: radial-gradient(1100px 720px at 50% 28%, #ffffff 0%, #eef6ff 55%, #dcebff 100%); }
.intro-main { width: min(860px, calc(100vw - 32px)); display: grid; justify-items: center; gap: 18px; padding: 28px 0 44px; }
.intro-brand { display: flex; align-items: center; gap: 10px; font: 700 17px/1 var(--display); color: var(--ink); justify-self: start; }
.intro-brand .logo { width: 30px; height: 30px; }
.intro-video { width: 100%; aspect-ratio: 16 / 9; display: block; border-radius: 28px; background: #eef6ff; object-fit: cover;
  box-shadow: 0 30px 70px rgba(15, 42, 71, .14), 0 0 0 1px rgba(217, 234, 251, .95); }
form.hold { display: grid; justify-items: center; gap: 10px; margin: 6px 0 0; padding: 0; background: none; border: 0; box-shadow: none; }
.hold-key { position: relative; width: 112px; height: 112px; padding: 0; border: 0; border-radius: 50%; display: grid; place-items: center;
  background: #fff; box-shadow: 0 16px 36px rgba(47, 128, 237, .18), inset 0 0 0 1px #d9eafb; cursor: pointer;
  touch-action: none; user-select: none; -webkit-user-select: none; -webkit-touch-callout: none; }
.hold-key:hover { transform: none; }
.hold-key:focus-visible { outline: 3px solid var(--blue-200); outline-offset: 4px; }
.hold-key svg { position: absolute; inset: 0; width: 100%; height: 100%; transform: rotate(-90deg); }
.hold-key .track { fill: none; stroke: #e4eefb; stroke-width: 6; }
.hold-key .fill { fill: none; stroke: var(--blue); stroke-width: 6; stroke-linecap: round; }
.hold-key .key { position: relative; font: 650 15px/1 var(--font); color: var(--ink); padding: 10px 14px 9px; border-radius: 10px;
  background: #f4f8ff; border: 1px solid #cfe1f7; box-shadow: 0 3px 0 #cfe1f7; transition: transform .08s, box-shadow .08s; }
form.hold.holding .key { transform: translateY(2px); box-shadow: 0 1px 0 #cfe1f7; }
form.hold.done .hold-key { background: var(--blue-50); }
.hold-text { margin: 4px 0 0; font-size: 17px; color: var(--ink-2); }
.hold-text kbd { font: 650 14px/1 var(--font); padding: 4px 9px; border-radius: 7px; border: 1px solid #cfe1f7; background: #fff; color: var(--ink);
  box-shadow: 0 2px 0 #cfe1f7; }
.hold-text .touch, .hold-key .k-touch { display: none; }
@media (hover: none) and (pointer: coarse) { .hold-text .keys, .hold-key .k-key { display: none; } .hold-text .touch, .hold-key .k-touch { display: inline; } }
form.hold .small { margin: 0; text-align: center; }
.intro details.other { width: min(400px, 100%); margin-top: 6px; }
.intro details.other summary { cursor: pointer; color: var(--ink-3); font-size: 14px; text-align: center; list-style: none; }
.intro details.other summary::-webkit-details-marker { display: none; }
.intro details.other[open] summary { margin-bottom: 12px; }
.intro .token-form { width: min(400px, 100%); display: grid; gap: 10px; background: var(--card); border: 1px solid rgba(219, 234, 251, .95);
  border-radius: 20px; padding: 20px; box-shadow: var(--sh-1); }
.intro .token-form label.check { font-size: 14px; }
.intro .token-form .small { margin: 0; }
.intro-why { margin: 4px 0 0; color: var(--ink-2); text-align: center; max-width: 520px; }
@media (max-width: 560px) { .intro-video { border-radius: 18px; } .hold-key { width: 100px; height: 100px; } }
"""

MANIFEST = """\
{
  "name": "QA Bot",
  "short_name": "QA Bot",
  "start_url": "/",
  "display": "standalone",
  "background_color": "#f5faff",
  "theme_color": "#2f80ed",
  "icons": [{"src": "/static/icon.svg", "sizes": "any", "type": "image/svg+xml"}]
}
"""

ICON = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="18" fill="#2f80ed"/>'
    '<path d="M16 34l10 10 22-24" fill="none" stroke="#fff" stroke-width="7" stroke-linecap="round" stroke-linejoin="round"/>'
    "</svg>"
)
