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


def default_nav(active: str = "") -> Safe:
    """The main links, for a page that brings no navigation of its own."""
    links = [("Projects", "/"), ("All bugs", "/bugs")]
    tools = [("Website audit", "/new"), ("Code checks", "/dashboard"), ("Test lab", "/machines")]
    code = active in {path for _name, path in CODE_TABS}

    def link(name: str, path: str) -> Safe:
        on = path == active or (path == "/dashboard" and code)
        return el("a", el("span", name), href=path, class_="nav on" if on else "nav")
    return el("nav", *[link(*item) for item in links], el("div", "Tools", class_="group-title"), *[link(*item) for item in tools],
              class_="side-nav", aria_label="Main")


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
    nav: Safe | None = None,
    tabs: Safe | None = None,
) -> bytes:
    """A whole page. With ``csrf`` (a logged-in device) it has the sidebar and the log-out button.

    ``script``: the page loads the one script file of the tool (/static/app.js). Only
    the pages of the AI QA engineer do; their answers carry a policy that allows it.
    ``head``: the head of the page (breadcrumbs, a title and buttons); the default is ``title``.
    ``nav``: the links of the sidebar; the default is the main links. ``tabs``: the parts of one app.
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
        links = nav if nav is not None else default_nav(active)
        from qa.icons import icon  # here: the icons are made of Safe, which is in this file

        logout = form("/logout", csrf, el("button", icon("leave"), "Log out", type="submit", class_="quiet"), class_="logout")
        side = el("aside", el("a", logo(), el("span", TITLE), href="/", class_="brand"), links, el("div", logout, class_="side-foot"),
                  class_="side")
        mobile = el("header", el("a", logo(), el("span", TITLE), href="/", class_="brand"),
                    el("details", el("summary", "Menu"), el("div", links, logout, class_="mnav-panel"), class_="mnav"),
                    class_="mtop")
        sub = Safe("")
        if active in {path for _name, path in CODE_TABS}:
            sub = el("nav", *[el("a", name, href=path, class_="on" if path == active else "") for name, path in CODE_TABS], class_="sub")
        warn = el("p", "Stopped by you: no new code run is started. Turn it on again on the Status page.", class_="warn") if stopped else Safe("")
        heading = head if head is not None else el("div", el("div", el("h1", title)), class_="page-head")
        content = el("main", tabs or Safe(""), heading, sub, warn, body, class_="wrap")
        document = "<!doctype html>" + el("html", page_head, el("body", side, mobile, content, class_="app"), lang="en")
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
    """The mark of QA Bot: a check on a green square."""
    return el(
        "svg",
        el("rect", width="32", height="32", rx="7", class_="logo-box"),
        el("path", d="m9 16.6 4.7 4.7L23.2 11", class_="logo-mark"),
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
  /* A white page on a warm grey window. Green is QA Bot's own colour and "passed"; red and amber are only for results. */
  --bg: #fff; --surface: #fff; --subtle: #f6f6f3; --ground: #eeeeea; --brand: #1b6e47; --brand-2: #155a3a;
  --line: #e6e6e3; --line-2: #cfcfca;
  --ink: #1d1d1b; --ink-2: #55554f; --ink-3: #75756e;
  --blue: #1f5fa8; --blue-600: #1f5fa8; --blue-700: #194d88; --blue-50: #f1f5fa; --blue-100: #d9e4f1; --blue-200: #a9c3e0;
  --good: #1b6e47; --good-ink: #1b6e47; --good-50: #f1f7f3; --good-line: #cde2d6;
  --bad: #b3261e; --bad-ink: #b3261e; --bad-50: #fcf3f2; --bad-line: #ecc9c6;
  --warn: #8a5a00; --warn-ink: #8a5a00; --warn-50: #fbf6ea; --warn-line: #e6d6b0;
  --gray: #8c8c85; --gray-ink: #55554f; --gray-50: #efefec;
  --r: 8px; --r-lg: 14px;
  --font: "Segoe UI Variable Text", "Segoe UI", system-ui, -apple-system, Roboto, "Helvetica Neue", Arial, sans-serif;
  --display: "Segoe UI Variable Display", "Segoe UI", system-ui, -apple-system, Roboto, "Helvetica Neue", Arial, sans-serif;
  --mono: Consolas, "Cascadia Mono", ui-monospace, monospace;
  --side: 236px;
}
*, *::before, *::after { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; scrollbar-color: #c2c2bb transparent; }
body { margin: 0; min-height: 100vh; font: 15px/1.55 var(--font); color: var(--ink); background: var(--bg); -webkit-font-smoothing: antialiased; }
a { color: var(--blue-600); text-decoration: none; }
a:hover { text-decoration: underline; }
h1, h2, h3 { font-family: var(--display); margin: 0; line-height: 1.25; color: var(--ink); }
h1 { font-size: 34px; font-weight: 600; letter-spacing: -.022em; line-height: 1.15; }
h2 { font-size: 19px; font-weight: 600; letter-spacing: -.01em; }
h3 { font-size: 13.5px; font-weight: 600; margin: 0 0 6px; color: var(--ink); }
code, .mono { font-family: var(--mono); font-size: .88em; }
:focus-visible { outline: 2px solid var(--blue); outline-offset: 2px; border-radius: var(--r); }
[hidden] { display: none !important; }
.muted { color: var(--ink-2); }
.faint { color: var(--ink-3); }
p.small, .small { font-size: 13px; color: var(--ink-3); }
p.small { margin: 4px 0 0; }
a.small { color: var(--blue-600); }
.hint { color: var(--ink-3); font-size: 13px; margin: 6px 0 0; max-width: 42rem; }
.lead { font-size: 14.5px; color: var(--ink-2); margin: 0 0 18px; max-width: 46rem; }

/* ---- the frame: a sidebar and the page ---- */
body.app { background: var(--ground); display: grid; grid-template-columns: var(--side) minmax(0, 1fr); }
aside.side { position: sticky; top: 0; height: 100vh; overflow-y: auto;
  display: flex; flex-direction: column; padding: 24px 12px 14px; }
.brand { display: flex; align-items: center; gap: 10px; font: 600 18px/1.2 var(--display); letter-spacing: -.01em; color: var(--ink); white-space: nowrap; padding: 0 12px 24px; }
.brand:hover { text-decoration: none; }
svg.logo { width: 26px; height: 26px; flex: none; }
.logo-box { fill: #1b6e47; }
.logo-mark { fill: none; stroke: #fff; stroke-width: 3.4; stroke-linecap: round; stroke-linejoin: round; }
svg.icon { width: 19px; height: 19px; flex: none; fill: none; stroke: currentColor; stroke-width: 1.7; stroke-linecap: round; stroke-linejoin: round; }
nav.side-nav { display: grid; gap: 2px; }
.group-title { font-size: 13px; color: #6a6a63; padding: 24px 12px 6px; }
a.nav { display: flex; align-items: center; gap: 11px; min-height: 36px; padding: 6px 12px; border-radius: var(--r); color: #44443f; font-size: 14.5px; }
a.nav:hover { background: #e4e4df; color: var(--ink); text-decoration: none; }
a.nav.on { background: #fff; color: var(--ink); font-weight: 600; box-shadow: 0 1px 2px rgba(29, 29, 27, .1); }
a.nav svg.icon { color: #7b7b73; }
a.nav:hover svg.icon { color: var(--ink-2); }
a.nav.on svg.icon { color: var(--brand); }
a.nav .name { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
a.nav .count { margin-left: auto; font-size: 13px; font-weight: 400; color: #6a6a63; font-variant-numeric: tabular-nums; }
.side-foot { margin-top: auto; padding-top: 12px; }
form.logout { margin: 0; }
form.logout button { width: 100%; justify-content: flex-start; gap: 11px; padding: 0 12px; font-weight: 400; }
form.logout button:hover { background: #e4e4df; }
form.logout button svg.icon { width: 19px; height: 19px; margin: 0; color: #7b7b73; }
nav.tabs { display: flex; gap: 26px; margin: 0 0 36px; border-bottom: 1px solid var(--line); overflow-x: auto; scrollbar-width: none; }
nav.tabs a { padding: 0 0 13px; color: var(--ink-2); font-size: 14.5px; white-space: nowrap; border-bottom: 2px solid transparent; }
nav.tabs a:hover { color: var(--ink); text-decoration: none; }
nav.tabs a.on { color: var(--ink); font-weight: 600; border-bottom-color: var(--brand); }
nav.tabs .count { margin-left: 5px; font-weight: 400; color: var(--ink-3); }
.mtop { display: none; }
main.wrap { min-width: 0; min-height: calc(100vh - 20px); margin: 10px 10px 10px 0; padding: 32px max(44px, calc((100% - 1180px) / 2)) 72px;
  background: var(--surface); border: 1px solid #e0e0db; border-radius: var(--r-lg); }
main.wrap:has(table.sheet) { padding-left: 44px; padding-right: 44px; }
.crumbs { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; font-size: 12.5px; color: var(--ink-3); margin: 0 0 6px; }
.crumbs a { color: var(--ink-2); }
.crumbs .sep { color: var(--line-2); }
.page-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; flex-wrap: wrap; margin-bottom: 32px; }
.page-head p { margin: 8px 0 0; color: var(--ink-2); font-size: 15px; }
.page-head .sub { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.actions-row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
nav.sub { display: flex; gap: 18px; margin: 0 0 18px; overflow-x: auto; }
nav.sub a { padding: 2px 0; color: var(--ink-2); font-size: 14px; white-space: nowrap; border-bottom: 1px solid transparent; }
nav.sub a.on { color: var(--ink); border-bottom-color: var(--ink); }
nav.sub a:hover { text-decoration: none; color: var(--ink); }
body.plain { display: grid; place-items: center; min-height: 100vh; padding: 16px; }
main.solo { background: var(--surface); padding: 28px; width: 100%; max-width: 400px; }
main.solo .brand { padding: 0 0 18px; }
main.solo h1 { margin-bottom: 8px; }
main.solo.wide { max-width: 1040px; padding: 28px 32px; }
body.plain.top { place-items: start center; padding-top: 40px; padding-bottom: 40px; }
.solo-head { display: flex; justify-content: space-between; align-items: center; gap: 1rem; flex-wrap: wrap; margin-bottom: 1rem; }
.solo-head .brand { margin: 0; padding: 0; }
nav.visitor { display: flex; gap: 1.2rem; font-weight: 600; }

/* ---- buttons and fields ---- */
button, .btn { font: inherit; font-size: 14.5px; height: 40px; padding: 0 17px; border-radius: var(--r); border: 1px solid var(--line-2);
  background: var(--surface); color: var(--ink); cursor: pointer; display: inline-flex; align-items: center; justify-content: center; gap: 6px; white-space: nowrap; }
button:hover, .btn:hover { border-color: var(--ink-3); text-decoration: none; }
button.primary, .btn.primary, form.check button, main.solo button { color: #fff; background: var(--brand); border-color: var(--brand); font-weight: 600; }
button.primary:hover, .btn.primary:hover, form.check button:hover, main.solo button:hover { background: var(--brand-2); border-color: var(--brand-2); }
button.soft, .btn.soft { background: var(--subtle); }
button.quiet, .btn.quiet { background: transparent; border-color: transparent; color: var(--ink-2); }
button.quiet:hover, .btn.quiet:hover { background: var(--gray-50); }
button.danger, .btn.danger { color: var(--bad-ink); }
button.danger:hover, .btn.danger:hover { background: var(--bad-50); border-color: var(--bad-line); }
button svg.icon, .btn svg.icon { width: 18px; height: 18px; margin-left: -3px; }
.btn.small, button.small { height: 32px; padding: 0 12px; font-size: 13.5px; }
button[disabled] { opacity: .5; pointer-events: none; }
main.solo button { width: 100%; height: 42px; margin-top: 16px; }
label { display: block; margin: 16px 0 5px; color: var(--ink); font-size: 14px; }
label.check { display: flex; gap: 9px; align-items: flex-start; font-weight: 400; color: var(--ink-2); font-size: 13.5px; cursor: pointer; }
label.check input { margin-top: 2px; width: 16px; height: 16px; accent-color: var(--brand); flex: none; }
input[type=text], input[type=password], input[type=url], input[type=email], input[type=time], select, textarea { font: inherit; height: 40px; padding: 0 12px; width: 100%;
  border: 1px solid var(--line-2); border-radius: var(--r); background: var(--surface); color: var(--ink); }
textarea { height: auto; min-height: 96px; padding: 8px 10px; resize: vertical; line-height: 1.5; }
input:focus, select:focus, textarea:focus { outline: 2px solid var(--blue); outline-offset: -1px; border-color: var(--blue); }
input[type=file] { width: 100%; padding: 12px; border: 1px dashed var(--line-2); border-radius: var(--r); background: var(--subtle); font: inherit; color: var(--ink-2); cursor: pointer; }
input[type=file]::file-selector-button { margin-right: 12px; height: 30px; padding: 0 12px; border: 1px solid var(--line-2); border-radius: var(--r); background: var(--surface); color: var(--ink); font: inherit; font-weight: 600; cursor: pointer; }
form { margin: .5rem 0; }
input[type=checkbox] { accent-color: var(--brand); }
form.run, form.inline { margin: 0; display: inline; }
form.inline > select { margin-bottom: 8px; }
form.row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 10px 0 0; }
form.row select { width: auto; }
.panel > form:not(.inline):not(.row), .panel > .field-row { max-width: 42rem; }
.panel > input, .panel > select, .panel > textarea { max-width: 42rem; }
.field-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 0 16px; }
.device-picks { display: flex; flex-wrap: wrap; gap: 8px 26px; margin: 0 0 12px; }
.device-picks label.check { margin: 0; color: var(--ink); }
.device-picks label.check:has(input:checked) { color: var(--ink); }
label.check.consent { color: var(--ink); max-width: 46rem; }
.kind-picker { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 10px; margin: 0 0 32px; }
.kind-opt { display: grid; align-content: start; gap: 4px; padding: 16px 18px; border: 1px solid var(--line-2); border-radius: var(--r); color: var(--ink); }
.kind-opt svg.icon { width: 26px; height: 26px; stroke-width: 1.5; margin-bottom: 6px; color: var(--ink-2); }
.kind-opt.on svg.icon { color: var(--brand); }
.kind-opt b { font-size: 14.5px; font-weight: 600; }
.kind-opt span { font-size: 12.5px; color: var(--ink-2); }
a.kind-opt:hover { border-color: var(--ink-3); text-decoration: none; }
.kind-opt.on { border-color: var(--brand); outline: 1px solid var(--brand); }
.kind-opt.off { opacity: .6; }

/* ---- surfaces ---- */
section.card, section.item, .panel { padding: 0; margin: 0 0 48px; min-width: 0; }
.panel h3 { margin-top: 16px; }
.panel > h3:first-child, .card-head + h3 { margin-top: 0; }
.card-head { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; flex-wrap: wrap; margin-bottom: 8px; }
.panel > h2 { margin-bottom: 8px; }
.card-head h2 { display: flex; gap: 8px; align-items: baseline; }
.grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 0 40px; margin-bottom: 0; }
.split { display: grid; grid-template-columns: minmax(0, 1.7fr) minmax(260px, 1fr); gap: 0 48px; align-items: start; }
.split > *, .grid-2 > *, .live-grid > * { min-width: 0; }
p.warn, p.note, p.info { padding: 12px 16px; margin: 0 0 24px; border-radius: var(--r); font-size: 14.5px; }
p.warn { background: var(--bad-50); color: var(--bad-ink); }
p.note { background: var(--good-50); color: var(--good-ink); }
p.info { background: var(--blue-50); color: var(--blue-700); }
pre { white-space: pre-wrap; overflow-wrap: anywhere; background: var(--subtle); border: 1px solid var(--line); padding: 10px 12px; border-radius: var(--r); margin: 6px 0; font-size: 12.5px; font-family: var(--mono); }
.empty { padding: 8px 0 24px; }
.empty h2 { margin-bottom: 4px; }
.empty p { max-width: 38rem; margin: 0; color: var(--ink-2); }
.empty .actions-row { margin-top: 16px; }

/* ---- numbers ---- */
.stats { display: flex; flex-wrap: wrap; gap: 14px 48px; margin-bottom: 36px; }
.stat { min-width: 0; }
.stat span { display: block; color: var(--ink-3); font-size: 13px; }
.stat b { display: block; font: 600 26px/1.3 var(--display); letter-spacing: -.015em; font-variant-numeric: tabular-nums; }
.stat small { display: block; color: var(--ink-3); font-size: 13px; }
.stat.good b { color: var(--good-ink); }
.stat.bad b { color: var(--bad); }
.stat.warn b { color: var(--warn-ink); }
progress { appearance: none; -webkit-appearance: none; width: 100%; height: 8px; border: 0; border-radius: 4px; background: var(--gray-50); overflow: hidden; display: block; }
progress::-webkit-progress-bar { background: var(--gray-50);  }
progress::-webkit-progress-value { background: var(--brand); }
progress::-moz-progress-bar { background: var(--brand); }
progress.good::-webkit-progress-value { background: var(--good); }
progress.good::-moz-progress-bar { background: var(--good); }
/* how a run went, as one line: passed, failed, not run */
svg.meter { display: block; width: 100%; height: 8px; border-radius: 4px; background: var(--gray-50); }
.meter-passed { fill: #2f8f60; }
.meter-failed { fill: #cf4037; }
.outcome { margin: 0 0 44px; }
.outcome svg.meter { height: 14px; border-radius: 7px; }
.outcome p { display: flex; flex-wrap: wrap; gap: 4px 28px; margin: 12px 0 0; color: var(--ink-2); }
.outcome b { color: var(--ink); font-variant-numeric: tabular-nums; }
.outcome .failed b { color: var(--bad); }
.outcome .passed b { color: var(--good); }

ul.apps svg.meter + .sub { margin-top: 7px; }

/* the apps on the first page: the whole row opens the app */
ul.apps { list-style: none; margin: 0 0 52px; padding: 0; border: 1px solid var(--line); border-radius: 12px; }
ul.apps li { position: relative; display: grid; grid-template-columns: minmax(0, 1.25fr) minmax(0, 1.5fr) 8.5rem 6rem; gap: 8px 32px; align-items: center; padding: 20px 24px; }
ul.apps li + li { border-top: 1px solid var(--line); }
ul.apps li:hover { background: #fafaf8; }
ul.apps li:first-child { border-radius: 11px 11px 0 0; }
ul.apps li:last-child { border-radius: 0 0 11px 11px; }
ul.apps li:only-child { border-radius: 11px; }
ul.apps .app-title { display: flex; align-items: center; gap: 16px; min-width: 0; }
ul.apps .app-title > div { min-width: 0; }
.app-sign { display: grid; place-items: center; width: 46px; height: 46px; flex: none; border-radius: 11px; background: #edf4ef; color: var(--brand); }
.app-sign svg.icon { width: 24px; height: 24px; stroke-width: 1.6; }
ul.apps .app-name { font: 600 18px/1.3 var(--display); letter-spacing: -.01em; color: var(--ink); }
ul.apps .app-name:hover { text-decoration: none; }
ul.apps .app-name::after { content: ""; position: absolute; inset: 0; }
ul.apps .app-bugs { position: relative; justify-self: end; color: var(--ink); }
ul.apps .sub { display: block; color: var(--ink-3); font-size: 13px; overflow-wrap: anywhere; }
ul.apps .app-result { display: flex; justify-content: space-between; gap: 12px; margin-bottom: 7px; }
.rate { font-variant-numeric: tabular-nums; white-space: nowrap; }
.rate small { color: var(--ink-3); font-size: 13px; margin-left: 8px; }
.change + .change { margin-top: 12px; }
.change ul { margin: 6px 0 0; padding-left: 18px; font-size: 13.5px; }
.change li .faint { margin-left: 6px; font-size: 12.5px; }
ul.gaps { list-style: none; margin: 0 0 12px; padding: 0; display: grid; gap: 10px; }
ul.gaps b, ul.gaps li > span { display: block; font-size: 13.5px; }
ul.gaps li > span { color: var(--ink-2); }
ul.gaps summary { cursor: pointer; color: var(--blue-700); font-size: 12.5px; margin-top: 2px; }
details.more { margin-top: 14px; } details.more summary { cursor: pointer; color: var(--blue-700); font-size: 13px; margin-bottom: 8px; }
ul.gaps ul { margin: 4px 0 0; padding-left: 18px; font-size: 12.5px; overflow-wrap: anywhere; }
ul.gaps ul li { border: 0; padding: 0; }
.panel > p + .scroll-x { margin-top: 12px; }
.overview { display: flex; gap: 2rem; align-items: center; flex-wrap: wrap; margin: 1rem 0; }
.rings { display: flex; gap: 1.4rem; }
.ring-box { display: grid; justify-items: center; gap: .3rem; color: var(--ink-3); font-size: 12.5px; }
svg.ring { width: 5rem; height: 5rem; }
.ring-back { fill: none; stroke: var(--gray-50); stroke-width: 7; }
.ring-front { fill: none; stroke: var(--blue); stroke-width: 7; stroke-linecap: round; }
.ring-front.good { stroke: var(--good); }
.ring-front.bad { stroke: var(--bad); }
.ring-text { font-size: 15px; font-weight: 600; text-anchor: middle; fill: var(--ink); }
.tiles { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: .6rem; flex: 1; min-width: 16rem; }
.tile { background: var(--subtle); border: 1px solid var(--line); border-radius: var(--r); padding: .6rem .8rem; }
.tile b { display: block; font-size: 1.2rem; font-weight: 600; line-height: 1.25; }
.tile span { color: var(--ink-3); font-size: 12.5px; }
.tile.good b { color: var(--good-ink); }
.tile.bad b { color: var(--bad); }
.tile.warn b { color: var(--warn-ink); }
.two { display: grid; grid-template-columns: repeat(auto-fit, minmax(18rem, 1fr)); gap: 1.6rem; border-top: 1px solid var(--line); padding-top: 1.2rem; }
ul.kinds, ul.checks { list-style: none; padding: 0; margin: 0; display: grid; gap: .55rem; }
ul.kinds li { display: grid; grid-template-columns: 9rem 1fr 2rem; align-items: center; gap: .7rem; }
ul.kinds b { text-align: right; }
svg.bar { width: 100%; height: .4rem; display: block; }
.bar-back { fill: var(--gray-50); }
.bar-front { fill: var(--blue); }
.bar-front.bad { fill: var(--bad); }
.bar-front.warn { fill: var(--warn); }
ul.checks li { display: grid; grid-template-columns: 3.2rem 9rem 1fr; align-items: baseline; gap: .5rem; }
ul.checks strong { font-weight: 600; }
ul.checks small { color: var(--ink-3); }
p.actions { display: flex; gap: 1.2rem; flex-wrap: wrap; margin: 1.2rem 0 0; font-weight: 600; }

/* ---- states ---- */
.pill svg.icon { width: 1.15em; height: 1.15em; margin-right: 5px; vertical-align: -.2em; stroke-width: 2; }
.pill { font-weight: 600; color: var(--gray-ink); white-space: nowrap; }
.pill.good, .pill.passed, .pill.closed, .pill.ready, .pill.done { color: var(--good-ink); }
.pill.bad, .pill.failed, .pill.critical, .pill.high { color: var(--bad-ink); }
.pill.medium, .pill.warn, .pill.stopped { color: var(--warn-ink); }
.pill.low, .pill.unknown, .pill.off, .pill.skipped, .pill.blocked, .pill.waiting, .pill.new, .pill.confirmed { font-weight: 400; }
.pill.live { color: var(--bad); }

/* ---- tables ---- */
.table-box { overflow: auto; margin: 0 0 24px; }
table { border-collapse: collapse; width: 100%; margin: 0; }
section.card table, .panel table { border: 0; }
main > table, .facts table { margin: .6rem 0 1.2rem; }
th, td { text-align: left; padding: 13px 24px 13px 0; border-bottom: 1px solid var(--line); vertical-align: top; }
th { color: var(--ink-3); font-weight: 400; font-size: 13px; white-space: nowrap; padding-top: 4px; padding-bottom: 8px; }
tbody tr:hover td { background: #fafaf8; }
th:last-child, td:last-child { padding-right: 0; }
td > a { color: var(--ink); }
td > a:hover { color: var(--blue-600); }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
td.new { font-weight: 600; color: var(--bad); }
td .sub { display: block; color: var(--ink-3); font-size: 13px; margin-top: 2px; }
td a b { color: var(--ink); }
td.faint.hide-sm { white-space: nowrap; }
.code { font-size: 13.5px; color: var(--ink-2); white-space: nowrap; }
.scroll-x { overflow-x: auto; }

/* ---- the test case sheet, like Excel ---- */
.sheet-tools { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 10px; }
.sheet-tools input[type=text] { width: 240px; }
.sheet-tools select { width: auto; min-width: 160px; }
.sheet-box { background: var(--surface); border: 1px solid var(--line-2); border-radius: var(--r); overflow: auto; max-height: 72vh; }
table.sheet { font-size: 13px; border-collapse: separate; border-spacing: 0; min-width: 1060px; }
table.sheet th, table.sheet td { border-bottom: 1px solid var(--line); border-right: 1px solid var(--line); padding: 7px 10px; vertical-align: middle; background: var(--surface); }
table.sheet thead th { position: sticky; z-index: 2; text-transform: none; letter-spacing: 0; font-size: 12px; color: var(--ink-2); background: var(--subtle); }
table.sheet thead tr.letters th { top: 0; height: 22px; padding: 2px; font-size: 11px; color: var(--ink-3); text-align: center; background: #f7f7f5; font-weight: 500; }
table.sheet thead tr.heads th { top: 22px; }
table.sheet td.rn, table.sheet th.rn { position: sticky; left: 0; z-index: 1; width: 40px; min-width: 40px; text-align: center; color: var(--ink-3); font-size: 11.5px; background: #f7f7f5; }
table.sheet thead th.rn { z-index: 3; }
table.sheet tbody tr:hover td { background: #fafaf8; }
table.sheet tbody tr:hover td.rn { background: #ededea; }
table.sheet td[data-edit] { cursor: text; }
table.sheet td.sel { box-shadow: inset 0 0 0 2px var(--blue); }
table.sheet td[contenteditable=true] { box-shadow: inset 0 0 0 2px var(--blue); background: var(--surface); outline: none; }
table.sheet tr.off td { color: var(--ink-3); text-decoration: line-through; }
table.sheet tr.off td.rn, table.sheet tr.off td:last-child { text-decoration: none; }
table.sheet tr[hidden] { display: none; }
table.sheet td:nth-child(4) { min-width: 220px; }
table.sheet td:nth-child(7) { min-width: 260px; color: var(--ink-2); }
table.sheet td:nth-child(8) { min-width: 150px; max-width: 230px; font-size: 12px; color: var(--ink-3); }
table.sheet td:nth-child(5), table.sheet td:nth-child(6) { white-space: nowrap; }
table.sheet td[data-edit=priority] { text-transform: capitalize; }
.src { font-size: 12px; color: var(--ink-3); margin-left: 6px; }

/* ---- the live run ---- */
.live-grid { display: grid; grid-template-columns: minmax(0, 1.5fr) minmax(300px, 1fr); gap: 16px; align-items: start; }
.stage { display: grid; justify-items: center; gap: 10px; background: transparent; }
.device { margin: 0 auto; max-width: 100%; position: relative; }
.device .screen { position: relative; overflow: hidden; background: #fff; display: grid; place-items: start center; }
.device .screen img { display: block; width: 100%; height: auto; }
.device .screen .faint { padding: 60px 20px; text-align: center; }
.device .chrome, .device .notch { display: none; }
.device.phone { width: 300px; border-radius: 40px; padding: 10px; background: #2b2b29; }
.device.phone .screen { height: 600px; border-radius: 30px; overflow-y: hidden; padding-top: 34px; align-content: start; }
.device.phone .notch { display: block; position: absolute; top: 18px; left: 50%; transform: translateX(-50%); width: 80px; height: 20px;  background: #111; z-index: 2; }
.device.android { width: 300px; border-radius: 34px; padding: 9px; background: #2b2b29; }
.device.android .screen { height: 620px; border-radius: 26px; overflow-y: hidden; background: #000; }
.device.android .notch { display: block; position: absolute; top: 19px; left: 50%; transform: translateX(-50%); width: 12px; height: 12px;
  border-radius: 50%; background: #111; z-index: 2; }
.device.tablet { width: 440px; border-radius: 26px; padding: 12px; background: #2b2b29; }
.device.tablet .screen { height: 580px; border-radius: 14px; }
.device.desktop { width: 100%; border-radius: var(--r); background: #fff; border: 1px solid var(--line-2); overflow: hidden; }
.device.desktop .chrome { display: flex; height: 36px; align-items: center; gap: 7px; padding: 0 12px; background: #f7f7f5; border-bottom: 1px solid var(--line); }
.device.desktop .chrome i { width: 10px; height: 10px; border-radius: 50%; background: #cfcfca; }
.device.desktop .chrome span { margin-left: 10px; flex: 1; height: 24px; line-height: 24px; padding: 0 10px; border-radius: var(--r); background: #fff; border: 1px solid var(--line);
  font-size: 12px; color: var(--ink-2); overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.device.desktop .screen { max-height: 520px; }
.shot-wrap { position: relative; display: block; width: 100%; }
.cursor { position: absolute; width: 22px; height: 22px; margin: -11px 0 0 -11px; border-radius: 50%; border: 2px solid var(--bad); background: rgba(220, 38, 38, .18);
  pointer-events: none; z-index: 3; transition: left .25s, top .25s; }
@media (prefers-reduced-motion: no-preference) { .cursor { animation: ping 1s ease-out infinite; } }
@keyframes ping { 0% { box-shadow: 0 0 0 0 rgba(220, 38, 38, .45); } 100% { box-shadow: 0 0 0 14px rgba(220, 38, 38, 0); } }
.now-line { font-size: 13px; color: var(--ink-2); text-align: center; min-height: 20px; margin: 0; }
.action-line { font-size: 13px; color: var(--ink); text-align: center; min-height: 20px; margin: 0; font-weight: 600; }
.counts { display: flex; gap: 6px; flex-wrap: wrap; margin: 10px 0 4px; }
ol.feed { list-style: none; padding: 0; margin: 0; display: grid; gap: 6px; max-height: 440px; overflow: auto; font-size: 13px; }
ol.feed li { display: grid; grid-template-columns: 58px 1fr; gap: 8px; }
ol.feed time { color: var(--ink-3); font-variant-numeric: tabular-nums; }
ol.feed li.bug span, ol.feed li.fail span { color: var(--bad-ink); }

/* ---- steps with pictures ---- */
ol.steps { list-style: none; padding: 0; margin: 0; counter-reset: s; }
ol.steps li { counter-increment: s; display: grid; grid-template-columns: 22px 1fr; gap: 8px; padding: 9px 0; border-bottom: 1px solid var(--line); }
ol.steps li::before { content: counter(s); color: var(--ink-3); font-variant-numeric: tabular-nums; }
ol.steps li.done::before, ol.steps li.passed::before { color: var(--good-ink); }
ol.steps li.failed { color: var(--bad-ink); }
ol.steps li.failed::before { color: var(--bad-ink); font-weight: 600; }
ol.steps li.now { font-weight: 600; }
ol.steps li.now::before { color: var(--ink); }
ol.steps li.waiting { color: var(--ink-3); }
ol.live-steps { gap: 4px; font-size: 13px; margin-bottom: 4px; max-height: 300px; overflow: auto; }
ol.live-steps li { padding: 5px 8px; }
.card-head.spaced { margin-top: 18px; }
.grid-2.spaced { margin-top: 14px; margin-bottom: 6px; }
#android ol.repro li { padding: 3px 0; font-size: 13px; }
ol.steps .shot { margin-top: 8px; display: block; width: fit-content; }
ol.steps .shot img { max-height: 160px; max-width: 100%; width: auto; border: 1px solid var(--line-2); border-radius: var(--r); display: block; background: #fff; }
ol.steps .shot:hover img { border-color: var(--blue); }
img.shot-big { display: block; width: 100%; height: auto; border: 1px solid var(--line-2); border-radius: var(--r); background: #fff; }
ol.repro { margin: 0; padding: 0; list-style: none; counter-reset: r; display: grid; gap: 6px; }
ol.repro li { counter-increment: r; display: flex; gap: 8px; align-items: baseline; padding: 2px 0; }
ol.repro li::before { content: counter(r) "."; width: 18px; color: var(--ink-3); flex: none; }
.field-row + .actions-row, input + .actions-row, select + .actions-row, .hint + .actions-row { margin-top: 14px; }
.kv { display: grid; grid-template-columns: 130px 1fr; gap: 7px 16px; margin: 0; max-width: 42rem; }
.kv dt { color: var(--ink-3); }
.kv dd { margin: 0; min-width: 0; overflow-wrap: anywhere; }
.ea { display: grid; grid-template-columns: 1fr 1fr; gap: 24px 48px; margin-bottom: 36px; }
.ea > div { min-width: 0; }
.ea > div.bad { color: var(--bad-ink); }
.ea b { display: block; font-size: 13px; font-weight: 400; color: var(--ink-3); margin-bottom: 2px; }

/* ---- machines ---- */
.machines { display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 24px 32px; margin-bottom: 40px; }
.machine { display: grid; gap: 4px; align-content: start; margin: 0; padding: 12px 0 0; border-top: 1px solid var(--line); }
.machine .row { display: flex; justify-content: space-between; align-items: center; }
.machine h2 { font-size: 14px; }
.machine p { margin: 0; font-size: 13px; color: var(--ink-2); overflow-wrap: anywhere; }
.machine.off { color: var(--ink-3); }

/* ---- older parts of the hub ---- */
ul.summary { padding: 0 0 0 1.2rem; margin: .4rem 0; }
ul.summary li { margin: .3rem 0; }
span.refs { color: var(--ink-3); font-size: .82rem; white-space: nowrap; }
span.num { color: var(--ink-3); font-weight: 600; font-size: .9rem; }
form.check { display: grid; gap: .2rem; max-width: 42rem; }
form.check .devices { display: flex; gap: 1.2rem; flex-wrap: wrap; }
form.check .devices label { display: flex; gap: .4rem; align-items: center; margin: .2rem 0; font-weight: 400; }
main.solo form.check button, main form.check button { width: auto; justify-self: start; margin-top: 1rem; }
.facts { display: grid; grid-template-columns: repeat(auto-fit, minmax(16rem, 1fr)); gap: 1rem; margin: 1.4rem 0 0; }
.facts section { min-width: 0; }
.facts ul { margin: .4rem 0 0; padding-left: 1.1rem; color: var(--ink-2); }
.facts li { margin: .25rem 0; }
section.issue { border-top: 1px solid var(--line); padding: 1rem 0; }
section.issue h3 { font-size: 14.5px; color: var(--ink); margin: 0 0 .3rem; display: flex; gap: .6rem; align-items: center; flex-wrap: wrap; }
section.issue p { margin: .3rem 0; }
.fix { background: var(--subtle); border-radius: var(--r); padding: .6rem .9rem; margin-top: .6rem; }
.fix b { color: var(--blue-700); }
.shots { display: flex; gap: 1rem; flex-wrap: wrap; align-items: flex-start; }
.shots figure { margin: 0; background: var(--surface); border: 1px solid var(--line); border-radius: var(--r); padding: .5rem; }
.shots img { display: block; max-height: 22rem; max-width: 100%; border-radius: var(--r); }
.shots figcaption { color: var(--ink-3); font-size: .85rem; text-align: center; margin-top: .3rem; }
div.waiting { text-align: center; padding: 2rem 0; color: var(--ink-2); }
svg.spin { width: 2.4rem; height: 2.4rem; }
.spin-arc { fill: none; stroke: var(--blue); stroke-width: 4; stroke-linecap: round; transform-origin: 25px 25px; animation: turn 1s linear infinite; }
@keyframes turn { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .spin-arc { animation: none; } }

/* ---- the login page: the intro video, then hold Space ---- */
body.intro { min-height: 100vh; display: grid; place-items: center; background: #fff; }
.intro-main { width: min(860px, calc(100vw - 32px)); display: grid; justify-items: center; gap: 18px; padding: 28px 0 44px; }
.intro-brand { display: flex; align-items: center; gap: 10px; font: 600 17px/1 var(--display); color: var(--ink); justify-self: start; }
.intro-brand .logo { width: 30px; height: 30px; }
.intro-video { width: 100%; aspect-ratio: 16 / 9; display: block; border-radius: var(--r); background: var(--subtle); object-fit: cover; }
form.hold { display: grid; justify-items: center; gap: 10px; margin: 6px 0 0; padding: 0; background: none; border: 0; box-shadow: none; }
.hold-key { position: relative; width: 112px; height: 112px; padding: 0; border: 0; border-radius: 50%; display: grid; place-items: center;
  background: #fff; cursor: pointer;
  touch-action: none; user-select: none; -webkit-user-select: none; -webkit-touch-callout: none; }
.hold-key:hover { background: #fff; }
.hold-key:focus-visible { outline: 3px solid var(--blue-200); outline-offset: 4px; }
.hold-key svg { position: absolute; inset: 0; width: 100%; height: 100%; transform: rotate(-90deg); }
.hold-key .track { fill: none; stroke: var(--line); stroke-width: 6; }
.hold-key .fill { fill: none; stroke: var(--brand); stroke-width: 6; stroke-linecap: round; }
.hold-key .key { position: relative; font: 600 15px/1 var(--font); color: var(--ink); padding: 10px 14px 9px; border-radius: 10px;
  background: var(--subtle); border: 1px solid var(--line-2); box-shadow: 0 3px 0 var(--line-2); transition: transform .08s, box-shadow .08s; }
form.hold.holding .key { transform: translateY(2px); box-shadow: 0 1px 0 var(--line-2); }
form.hold.done .hold-key { background: var(--subtle); }
.hold-text { margin: 4px 0 0; font-size: 17px; color: var(--ink-2); }
.hold-text kbd { font: 600 14px/1 var(--font); padding: 4px 9px; border-radius: 7px; border: 1px solid var(--line-2); background: #fff; color: var(--ink); box-shadow: 0 2px 0 var(--line-2); }
.hold-text .touch, .hold-key .k-touch { display: none; }
@media (hover: none) and (pointer: coarse) { .hold-text .keys, .hold-key .k-key { display: none; } .hold-text .touch, .hold-key .k-touch { display: inline; } }
form.hold .small { margin: 0; text-align: center; }
.intro details.other { width: min(400px, 100%); margin-top: 6px; }
.intro details.other summary { cursor: pointer; color: var(--ink-3); font-size: 13.5px; text-align: center; list-style: none; }
.intro details.other summary::-webkit-details-marker { display: none; }
.intro details.other[open] summary { margin-bottom: 12px; }
.intro .token-form { width: min(400px, 100%); display: grid; gap: 8px; background: #fff; border: 1px solid var(--line); border-radius: var(--r); padding: 18px; }
.intro .token-form label.check { font-size: 13.5px; }
.intro .token-form .small { margin: 0; }
.intro-why { margin: 4px 0 0; color: var(--ink-2); text-align: center; max-width: 520px; }

/* ---- small screens ---- */
@media (max-width: 960px) {
  .split, .live-grid { grid-template-columns: 1fr; }
  .ea { grid-template-columns: 1fr; }
}
@media (max-width: 860px) {
  body.app { display: block; }
  aside.side { display: none; }
  .mtop { display: flex; position: sticky; top: 0; z-index: 30; align-items: center; justify-content: space-between; gap: 12px; height: 52px; padding: 0 16px;
    background: var(--surface); border-bottom: 1px solid var(--line); }
  .mtop .brand { padding: 0; }
  details.mnav > summary { list-style: none; cursor: pointer; display: inline-flex; align-items: center; gap: 6px; height: 34px; padding: 0 12px; border: 1px solid var(--line-2); border-radius: var(--r); font-weight: 600; font-size: 13.5px; background: var(--surface); }
  details.mnav > summary::-webkit-details-marker { display: none; }
  details.mnav[open] > .mnav-panel { position: fixed; top: 52px; left: 0; right: 0; bottom: 0; overflow-y: auto; background: var(--surface); padding: 10px 16px 24px; border-top: 1px solid var(--line); }
  body.app { background: var(--surface); }
  main.wrap, main.wrap:has(table.sheet) { margin: 0; border: 0; border-radius: 0; padding: 20px 16px 48px; }
  h1 { font-size: 27px; }
  ul.apps li { grid-template-columns: minmax(0, 1fr) auto; padding: 16px; }
  ul.apps .app-score { grid-column: 1 / -1; grid-row: 2; }
  .hide-sm { display: none; }
  table.stack thead { display: none; }  /* a row becomes a card, so its buttons are on the screen */
  table.stack tr { display: block; padding: 10px 0; border-bottom: 1px solid var(--line); }
  table.stack td { display: block; border: 0; padding: 4px 0; }
  .kv { grid-template-columns: 1fr; gap: 2px; }
  .kv dd { margin-bottom: 8px; }
  .page-head { margin-bottom: 26px; }
  .panel > form.inline > button { height: auto; min-height: 34px; padding: 6px 12px; white-space: normal; }  /* a long label breaks, the page never gets wider */
  .sheet-tools input[type=text] { width: 100%; }
  .tiles { grid-template-columns: repeat(2, minmax(0, 1fr)); min-width: 0; }
  ul.kinds li { grid-template-columns: 7rem 1fr 2rem; }
  ul.checks li { grid-template-columns: 3.2rem 1fr; }
  ul.checks li small { grid-column: 2; }
  .device.desktop .screen { max-height: 360px; }
  .device.phone { width: 260px; }
  .device.phone .screen { height: 520px; }
  .device.tablet { width: 100%; }
    .hold-key { width: 100px; height: 100px; }
}
@media print {
  aside.side, .mtop, .actions-row, nav.sub, nav.tabs, .crumbs { display: none !important; }
  body.app { display: block; background: #fff; }
  main.wrap { margin: 0; padding: 0; border: 0; }
  .panel, .stat { break-inside: avoid; }
}
"""

MANIFEST = """\
{
  "name": "QA Bot",
  "short_name": "QA Bot",
  "start_url": "/",
  "display": "standalone",
  "background_color": "#ffffff",
  "theme_color": "#ffffff",
  "icons": [{"src": "/static/icon.svg", "sizes": "any", "type": "image/svg+xml"}]
}
"""

ICON = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#1b6e47"/>'
    '<path d="M18 33l9.4 9.4L46.4 22" fill="none" stroke="#fff" stroke-width="7" stroke-linecap="round" stroke-linejoin="round"/>'
    "</svg>"
)
