"""What the numbers of a project mean: how a run ended, what to fix first, what changed, what was not tested.

Plain functions over the stored data. The pages (qa.studio.web) only show what these say.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from qa.studio import plan
from qa.studio.db import Bug, Case, Project, Result, Run, Seen
from qa.studio.explore import normal, worth_opening
from qa.studio.inside import login_step

_SEVERITY = {"high": 0, "medium": 1, "low": 2}


def percent(passed: int, ran: int) -> int:
    """The pass rate. 100 only when everything passed, 0 only when nothing did: 299 of 300 is 99, never 100."""
    if not ran or not passed:
        return 0
    return 100 if passed >= ran else min(99, max(1, round(100 * passed / ran)))


def not_run(counts: Mapping[str, int]) -> int:
    return counts.get("skipped", 0) + counts.get("blocked", 0)


def verdict(counts: Mapping[str, int]) -> tuple[str, str]:
    """The colour and the words for results that are in: never green while something failed or did not run."""
    if counts.get("failed", 0):
        return "failed", f"{counts['failed']} failed"
    if not counts.get("passed", 0):
        return "unknown", "Nothing ran"
    if not_run(counts):
        return "warn", f"{not_run(counts)} not run"
    return "passed", "All passed"


def outcome(run: Run, counts: Mapping[str, int]) -> tuple[str, str | None]:
    """The colour and the words of a run. "Done" says only that it ended, so a run that ended says how."""
    return verdict(counts) if run.state == "done" else (run.state, None)


def failed_tests(cases: Iterable[Case], results: Iterable[Result]) -> list[tuple[int, str]]:
    """What "Run failed tests" runs: (case id, screen) of each failure whose case still can run."""
    can_run = {c.id for c in cases if c.enabled}
    return [(r.case_id, r.device) for r in results if r.state == "failed" and r.case_id in can_run]


def fix_first(bugs: Iterable[Bug], limit: int = 5) -> list[Bug]:
    """The bugs to look at first: the worst, then the oldest. One that is marked as fixed waits for a run, not for you."""
    waiting = [b for b in bugs if b.state in ("new", "confirmed")]
    return sorted(waiting, key=lambda b: (_SEVERITY.get(b.severity, 3), b.created_at, b.id))[:limit]


@dataclass
class Change:
    """The newest run against the one before it. Each entry is (case id, screen)."""

    before: Run
    broken: list[tuple[int, str]] = field(default_factory=list)  # passed before, fails now
    fixed: list[tuple[int, str]] = field(default_factory=list)  # failed before, passes now
    still: list[tuple[int, str]] = field(default_factory=list)  # failed before, fails now
    new_failed: list[tuple[int, str]] = field(default_factory=list)  # fails now, had no result before

    def words(self) -> str:
        parts = [f"{len(found)} {word}" for found, word in
                 ((self.broken, "now fail"), (self.new_failed, "new that fail"), (self.fixed, "now pass"), (self.still, "still fail")) if found]
        return " · ".join(parts) or "no change"


def change(before: Run, old: Iterable[Result], new: Iterable[Result]) -> Change:
    was = {(r.case_id, r.device): r.state for r in old if r.state in ("passed", "failed")}
    found = Change(before)
    for result in new:
        key = (result.case_id, result.device)
        if result.state == "failed":
            {"passed": found.broken, "failed": found.still}.get(was.get(key, ""), found.new_failed).append(key)
        elif result.state == "passed" and was.get(key) == "failed":
            found.fixed.append(key)
    return found


@dataclass
class Gap:
    """Something that no test looked at."""

    title: str
    text: str
    items: list[str] = field(default_factory=list)


def unread_links(pages: Iterable[dict[str, Any]], start: str) -> list[str]:
    """Pages of the app that were found but not read. Reading notes them down; for an app that was read by an older
    QA Bot they are worked out from the links."""
    pages = list(pages)
    read = {normal(str(p.get("url") or "")) for p in pages}
    if any("not_read" in p for p in pages):
        found = [str(url) for p in pages for url in p.get("not_read") or []]
    else:
        found = [normal(str(link.get("href", ""))) for p in pages for link in p.get("links") or []
                 if worth_opening(str(link.get("href", "")), str(link.get("text", "")), start, inside=bool(p.get("login")))]
    return [url for url in dict.fromkeys(found) if url not in read]


def gaps(project: Project, pages: list[dict[str, Any]], cases: list[Case], last: Run | None, results: list[Result],
         seen: Iterable[Seen] = ()) -> list[Gap]:
    """What the pass rate says nothing about."""
    found: list[Gap] = []

    def add(n: int, one: str, many: str, text: str, items: Iterable[str] = ()) -> None:
        if n:
            found.append(Gap(one if n == 1 else many.format(n=n), text, list(items)))

    if last is None:
        if cases:
            found.append(Gap("No run yet", "The test cases are written, but none of them ran."))
    else:
        ran = {r.case_id for r in results if r.state in ("passed", "failed")}
        tried = {r.case_id for r in results}
        count = sum(r.state in ("skipped", "blocked") for r in results)
        add(count, "1 result was not run", "{n} results were not run", "The newest run could not do them. Open the run to see why.")
        fresh = [c for c in cases if c.enabled and c.id not in tried and c.id not in ran]
        if last.state not in ("queued", "running"):
            add(len(fresh), "1 test case is not in the newest run", "{n} test cases are not in the newest run", "Run all tests to include them.",
                [f"{c.code} {c.title}" for c in fresh])
        missing = [d for d in project.devices if d not in last.devices]
        add(len(missing), "1 screen is not in the newest run", "{n} screens are not in the newest run", ", ".join(missing).capitalize() + ".")
    off = [c for c in cases if not c.enabled]
    add(len(off), "1 test case is turned off", "{n} test cases are turned off", "They are never run.", [f"{c.code} {c.title}" for c in off])
    if not pages:
        return found
    if project.kind != "web":
        found.append(Gap("Only the first screen was read", "Screens that open later have no test cases of their own."))
        return found
    told = " ".join(r.actual for r in results if r.state == "failed")
    unread = [url for url in unread_links(pages, project.url) if f"{url} answers " not in told]  # a broken link is a bug already
    add(len(unread), "1 page was found but not read", "{n} pages were found but not read",
        "These have no test cases. “Read the app again” can read more pages.", unread)
    twins = [p for p in pages if p.get("like")]
    add(len(twins), "1 page is only opened", "{n} pages are only opened",
        "They are built like another page with other data. All checks are done on the first page of each kind.",
        [f"{plan.page_name(p)} (like {p['like']})" for p in twins])
    inside = [p for p in pages if p.get("login")]
    if project.login_user:
        if inside:
            seen = list(seen)
            if not project.other_user and not any(s.who for s in seen):
                found.append(Gap("Other users", f"Only {project.login_user} was used. With another test account (see “Who sees what”) QA Bot "
                                                "tests what other users must not see."))
            elif not seen:
                found.append(Gap("The second user", f"The pages of {project.login_user} were not compared with {project.other_user} yet. "
                                                    "Read the app again to do that."))
            open_ones = [s for s in seen if s.state in ("shown", "leak") and not s.decision]
            add(len([s for s in open_ones if s.who or project.other_user]), "1 page needs your decision", "{n} pages need your decision",
                "Another user gets them too. Say on “Who sees what” if that is right.", [s.name for s in open_ones])
        else:
            found.append(Gap("The pages behind the login", "The test account was not used to read them." + (
                "" if project.may_change else " A login sends a form, and sending forms is off for this app.")))
    elif login_step(pages, ("user", "secret")) is not None:
        found.append(Gap("The pages behind the login", "The app has a login, but this project has no test account."))
    people = {plan.form_name(form, p) for p in pages for form in p.get("forms") or [] if plan.needs_a_person(form, p)}
    add(len(people), "1 form needs another user", "{n} forms need another user",
        "QA Bot knows no other user of the app, so it tests only what these forms refuse.", sorted(people))
    if not project.may_change:
        forms = sum(len(p.get("forms") or []) for p in pages)
        add(forms, "1 form was not sent", "{n} forms were not sent", "Sending forms is off for this app, so saving was not tested.")
    return found
