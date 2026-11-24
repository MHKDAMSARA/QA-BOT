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

TITLE = "QA hub"
TABS = (("Dashboard", "/dashboard"), ("Runs", "/runs"), ("Review", "/review"), ("Ask", "/ask"), ("Status", "/status"))
_VOID = frozenset({"input", "br", "meta", "link", "hr"})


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


def page(title: str, body: Safe, *, csrf: str = "", active: str = "", stopped: bool = False) -> bytes:
    """A whole page. With ``csrf`` (a logged-in device) it has the tabs and the log-out button."""
    head = el(
        "head",
        el("meta", charset="utf-8"),
        el("meta", name="viewport", content="width=device-width, initial-scale=1"),
        el("title", f"{title} - {TITLE}"),
        # The address changes when the style changes, so a browser never shows an old style.
        el("link", rel="stylesheet", href=f"/static/hub.css?v={style_version()}"),
        el("link", rel="manifest", href="/static/manifest.webmanifest"),
        el("link", rel="icon", href="/static/icon.svg"),
    )
    parts: list[object] = []
    if csrf:
        tabs = [el("a", name, href=path, class_="tab on" if path == active else "tab") for name, path in TABS]
        logout = form("/logout", csrf, el("button", "Log out", type="submit", class_="quiet"), class_="inline")
        parts.append(el("nav", el("span", "QA hub", class_="brand"), *tabs, logout))
    if stopped:
        parts.append(el("p", "Stopped by you: no new run is started. Turn it on again on the Status page.", class_="warn"))
    parts.append(el("main", el("h1", title), body))
    document = "<!doctype html>" + el("html", head, el("body", *parts), lang="en")
    return document.encode("utf-8")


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


def _checks(card: ProjectCard) -> Safe:
    rows = [
        el("li", el("span", "ON" if on else "OFF", class_="pill good" if on else "pill off"), " ", el("strong", name), " ", words)
        for name, on, words in card.checks
    ]
    return el("ul", *rows, class_="checks")


def dashboard_page(cards: Sequence[ProjectCard], stopped: bool, csrf: str = "", working: bool = False, message: str = "") -> Safe:
    if not cards:
        return note('No project yet. On the machine of the tool, use "qa auto" in a project folder.')
    ready = [card for card in cards if not card.problem]
    top = el(
        "div",
        _tile(len(cards), "projects"),
        _tile(sum(1 for card in ready if card.green), "with all tests green", "good"),
        _tile(sum(card.bugs for card in ready), "bugs with proof", "bad" if any(card.bugs for card in ready) else "good"),
        _tile(sum(card.waiting for card in ready), "items wait for you", "warn" if any(card.waiting for card in ready) else "good"),
        class_="tiles hero",
    )
    parts: list[object] = [note(message), top]
    if working:
        parts.append(note("A run is working now. Open this page again in a minute to see the result."))
    for card in cards:
        if card.problem:
            parts.append(el("section", el("h2", card.name), note(card.problem, "warn"), class_="card"))
            continue
        state = el("span", "all tests pass" if card.green else "needs a look", class_="pill good" if card.green else "pill bad")
        tiles = el(
            "div",
            _tile(f"{card.tests_passed}/{card.tests_total}", "tests passed", "good" if card.tests_failed == 0 else "bad"),
            _tile(card.coverage, "of the code is run by tests"),
            _tile(card.bugs, "bugs with proof", "bad" if card.bugs else "good"),
            _tile(card.gaps, "gaps in the tests", "warn" if card.gaps else "good"),
            _tile(card.waiting, "wait for your decision", "warn" if card.waiting else "good"),
            _tile(card.new, "new in this run", "bad" if card.new else "good"),
            _tile(card.not_tested, "areas not tested", "warn" if card.not_tested else "good"),
            class_="tiles",
        )
        kinds = ", ".join(f"{number} {name}" for name, number in card.kinds) or "none"
        bars = el(
            "p",
            el("label", "Tests that pass ", el("meter", min="0", max=str(max(card.tests_total, 1)), value=str(card.tests_passed))),
            class_="bars",
        )
        run_now = form(
            "/run", csrf, hidden("project", card.name), el("button", "Run all checks now", type="submit"), class_="inline run"
        ) if csrf and not stopped else Safe("")
        parts.append(
            el(
                "section",
                el("h2", card.name, " ", state),
                el("p", f"Run {card.run_id}, commit {card.commit}, started {card.started}.", class_="small"),
                tiles,
                bars,
                el("p", f"Findings by kind: {kinds}.", class_="small"),
                el("h3", "What is checked"),
                _checks(card),
                run_now,
                el(
                    "p",
                    link("Full report", f"/runs/{card.run_id}"),
                    " | ",
                    link("Review the items", "/review", project=card.name),
                    " | ",
                    link("Ask a question", "/ask", project=card.name),
                ),
                class_="card",
            )
        )
    if stopped:
        parts.append(note("Runs are stopped. Turn them on again on the Status page.", "warn"))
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
        parts.append(el("h2", "Summary by the local model"))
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
  --ice: #eaf5fb; --ice-deep: #d3eaf6; --line: #cfe3ee; --white: #ffffff;
  --ink: #17303d; --soft: #5b7785; --blue: #2b8cc4; --blue-dark: #1f6f9e;
  --good: #1f9d6b; --bad: #d64545; --warn: #c98a12;
}
* { box-sizing: border-box; }
body { font-family: "Segoe UI", system-ui, -apple-system, sans-serif; margin: 0; line-height: 1.5;
  background: var(--ice); color: var(--ink); }
nav { display: flex; flex-wrap: wrap; gap: .25em; align-items: center; padding: .6em 1em;
  background: var(--white); border-bottom: 1px solid var(--line); position: sticky; top: 0; }
main { padding: 1.2em 1em 3em; max-width: 64em; margin: 0 auto; }
h1 { font-size: 1.5em; font-weight: 600; margin: .2em 0 .8em; }
h2 { font-size: 1.1em; font-weight: 600; margin: 1.4em 0 .4em; }
h3 { font-size: 1em; margin: .8em 0 .2em; }
a { color: var(--blue-dark); }
a.tab { padding: .45em .9em; border-radius: 999px; text-decoration: none; color: var(--soft); font-weight: 500; }
a.tab.on { background: var(--ice-deep); color: var(--blue-dark); }
pre { white-space: pre-wrap; overflow-wrap: anywhere; background: var(--white); border: 1px solid var(--line);
  padding: .8em 1em; border-radius: 12px; margin: .4em 0; font-size: .92em; }
table { border-collapse: collapse; width: 100%; background: var(--white); border: 1px solid var(--line);
  border-radius: 12px; overflow: hidden; }
th, td { text-align: left; padding: .55em .8em; border-bottom: 1px solid var(--line); }
th { color: var(--soft); font-weight: 500; font-size: .9em; background: #f6fbfe; }
tr:last-child td { border-bottom: 0; }
td.new { font-weight: 700; color: var(--bad); }
form { margin: .5em 0; }
form.inline { margin: 0 0 0 auto; }
form.row { display: flex; flex-wrap: wrap; gap: .4em; align-items: center; }
label { display: block; margin: .7em 0 .25em; color: var(--soft); font-size: .92em; }
label.check { display: flex; gap: .4em; align-items: baseline; }
input[type=text], input[type=password], select { font-size: 1em; padding: .6em .8em; width: 100%;
  border: 1px solid var(--line); border-radius: 10px; background: var(--white); color: var(--ink); }
form.row select { width: auto; }
button { font-size: 1em; padding: .55em 1.1em; margin: .3em 0; border-radius: 10px; border: 1px solid var(--blue);
  background: var(--blue); color: var(--white); cursor: pointer; font-weight: 500; }
button:hover { background: var(--blue-dark); }
button.quiet { background: var(--white); color: var(--blue-dark); border-color: var(--line); }
button.danger { background: var(--white); border-color: var(--bad); color: var(--bad); font-weight: 600; }
p.warn { background: #fdecec; border-left: 4px solid var(--bad); padding: .5em .8em; border-radius: 8px; }
p.note { background: #e7f6ef; border-left: 4px solid var(--good); padding: .5em .8em; border-radius: 8px; }
p.small { font-size: .9em; color: var(--soft); }
section.item, section.card { background: var(--white); border: 1px solid var(--line); border-radius: 14px;
  padding: .4em 1em .8em; margin: 1em 0; }
section.card h2 { margin-top: .6em; }
div.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(8.5em, 1fr)); gap: .7em; margin: .6em 0; }
div.tile { background: var(--ice); border-radius: 12px; padding: .7em .9em; }
div.tile b { display: block; font-size: 1.6em; font-weight: 600; line-height: 1.2; }
div.tile span { color: var(--soft); font-size: .88em; }
div.tile.good b { color: var(--good); }
div.tile.bad b { color: var(--bad); }
div.tile.warn b { color: var(--warn); }
span.pill { display: inline-block; padding: .15em .7em; border-radius: 999px; font-size: .85em; font-weight: 600; }
span.pill.good { background: #e7f6ef; color: var(--good); }
span.pill.bad { background: #fdecec; color: var(--bad); }
span.pill.off { background: #eef2f4; color: var(--soft); }
span.brand { font-weight: 700; color: var(--blue-dark); margin-right: .8em; letter-spacing: .02em; }
div.tiles.hero div.tile { background: var(--white); border: 1px solid var(--line); }
ul.checks { list-style: none; padding: 0; margin: .3em 0; }
ul.checks li { padding: .25em 0; color: var(--soft); }
ul.checks strong { color: var(--ink); font-weight: 600; }
meter { width: 100%; height: 1em; }
form.run { margin: .6em 0 0; }
section.card { box-shadow: 0 2px 10px rgba(43, 140, 196, .08); }
"""

MANIFEST = """\
{
  "name": "QA hub",
  "short_name": "QA hub",
  "start_url": "/dashboard",
  "display": "standalone",
  "background_color": "#eaf5fb",
  "theme_color": "#2b8cc4",
  "icons": [{"src": "/static/icon.svg", "sizes": "any", "type": "image/svg+xml"}]
}
"""

ICON = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="12" fill="#2b8cc4"/>'
    '<path d="M16 34l10 10 22-24" fill="none" stroke="#fff" stroke-width="7" stroke-linecap="round" stroke-linejoin="round"/>'
    "</svg>"
)
