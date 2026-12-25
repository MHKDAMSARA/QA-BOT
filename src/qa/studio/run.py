"""Run the test cases of a project in a real browser, the way a QA engineer does them by hand.

For every case on every device of the run: forget cookies, do the steps, take a picture
after each step, then do the checks. A case that fails is run once more: when it passes
the second time it is marked as flaky, not as a bug. A case that fails twice gets a bug
with its steps, the expected and the actual result, and the pictures. A bug whose check
passes again in a later run is closed.

The checks have fixed meanings and are decided by code, never by the model.
"""

from __future__ import annotations

import re
import shutil
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from qa import devtools
from qa.studio import access, inside, plan
from qa.studio.browse import Browse, NotShown, StepProblem
from qa.studio.db import Case, Project, Run, Studio
from qa.studio.live import LiveScreen
from qa.studio.plan import says_not_found

_ERROR_WORDS = re.compile(
    r"required|invalid|not valid|please (?:enter|fill|provide|select|choose|use)|is wrong|incorrect|error|"
    r"must be|must contain|can't be blank|cannot be (?:blank|empty)|too short|too long|not match|doesn't match|failed",
    re.I,
)


class RunStopped(Exception):
    """The owner stopped the run."""


@dataclass
class Outcome:
    ok: bool
    actual: str
    failed_check: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)
    blocked: bool = False  # the case could not be tried (another case owns the reason)


def short(value: str, limit: int = 40) -> str:
    return value if len(value) <= limit else value[: limit - 1] + "…"


def describe(step: dict[str, Any]) -> str:
    """The step in words, as a QA engineer writes it."""
    action, label = step.get("do"), str(step.get("field") or "the field")
    if action == "open":
        return f"Open {step.get('url')}"
    if action == "login":
        return "Log in with the second test account" if step.get("as") == access.OTHER else "Log in with the test account"
    if action == "fill":
        value = str(step.get("value", ""))
        return f"Leave {label} empty" if not value else f"Type “{short(value)}” in {label}"
    if action == "secret":
        return f"Type the test password in {label}"
    if action == "choose":
        return f"Choose “{short(str(step.get('value', '')))}” in {label}"
    if action == "tick":
        return f"Tick {label}"
    if action == "click":
        return f"Click “{short(str(step.get('what') or 'the button'))}”"
    # the steps of desktop apps
    if action == "wait":
        return f"Wait {step.get('s')} seconds"
    if action == "click_text":
        return f"Click “{short(str(step.get('text')))}”"
    if action == "tap_text":
        return f"Tap “{short(str(step.get('text')))}”"
    if action == "type":
        return f"Type “{short(str(step.get('value', '')))}”"
    if action == "key":
        keys = str(step.get("keys"))
        return {"KEYCODE_BACK": "Press the Back button", "KEYCODE_HOME": "Press the Home button"}.get(keys, f"Press {keys}")
    if action == "close":
        return "Click the close button of the window"
    return str(action)


def fingerprint(case: Case, check: str) -> str:
    return f"case:{case.id}:{check}"


def bug_title(case: Case, check: str, actual: str) -> str:
    """A short title that says what is wrong."""
    titles = {
        "rejected": case.title.replace(" is refused", " is accepted"),
        "accepted": f"{case.feature}: valid data is not accepted",
        "opens": f"{case.feature} does not open",
        "private": f"The second user can see {case.feature}",
        "no_script_errors": f"Script error on {case.feature}",
        "no_broken_files": f"Missing files on {case.feature}",
        "fits_screen": f"{case.feature} is wider than the screen",
        "links_ok": f"Broken links on {case.feature}",
        "images_alt": f"Pictures without alt text on {case.feature}",
        "fields_labelled": f"Fields without a label on {case.feature}",
        "fast": f"{case.feature} loads slowly",
        "max_length": case.title.replace("takes at most", "takes more than"),
        "logged_in": "Login with the test account does not work",
        "not_logged_in": "Login works with a wrong password",
        "step": f"{case.title}: a step cannot be done",
        # desktop apps
        "window_shown": "The app does not start: it shows no window",
        "window_title": "The window has no title",
        "no_error_window": f"{case.title}: an error window opens",
        "still_running": case.title.replace("keeps running for", "stops within").replace("keeps running", "stops (crash)"),
        "closed": "The app does not close with the close button",
        # Android apps
        "app_opens": "The app does not open",
        "no_crash": _crash_title(case.title),
        "labels": "Buttons without a label for TalkBack",
        "touch_targets": "Touch targets smaller than 48 dp",
    }
    return short(titles.get(check, case.title), 90)


def _crash_title(title: str) -> str:
    """The title of a crash bug, from the title of the case."""
    if title.endswith("installs and opens"):
        return "The app crashes when it opens"
    if m := re.fullmatch(r"(.+) keeps running for (.+)", title):
        return f"{m[1]} crashes within {m[2]}"
    if m := re.fullmatch(r"(Tap “.+”): (.+) keeps running", title):
        return f"{m[1]}: {m[2]} crashes"
    if m := re.fullmatch(r"The Back button works in (.+)", title):
        return f"{m[1]} crashes on the Back button"
    return f"{title}: the app crashes"


_HEADING_JS = "((e) => e ? e.innerText.trim() : '')([...document.querySelectorAll('h1, h2')].find(e => e.offsetParent !== null))"


class Runner:
    # An error of this kind ends the whole run (the browser or the test machine is gone).
    FATAL: tuple[type[Exception], ...] = (devtools.BrowserError,)
    FATAL_WORDS = "The browser stopped"
    SEVERE = ("opens", "private", "no_script_errors", "not_logged_in", "window_shown", "still_running", "no_error_window", "app_opens", "no_crash")

    def __init__(self, studio: Studio, shots: Path, *, should_stop: Callable[[int], bool] = lambda _run: False,
                 executable: str | None = None, browse_factory: Callable[[str], Browse] | None = None,
                 live: LiveScreen | None = None) -> None:
        self.studio = studio
        self.shots = shots
        self.should_stop = should_stop
        self.live = live or LiveScreen()
        self._factory = browse_factory or (lambda url: Browse(url, executable=executable))

    # ------------------------------------------------------------------ run

    def run(self, run_id: int) -> None:
        studio = self.studio
        self._sessions: dict[str, dict[str, Any]] = {}  # the login of each account in this run, for the pages behind it
        self._no_login: dict[str, str] = {}
        run = studio.run(run_id)
        project = studio.project(run.project_id)
        cases = studio.cases(project.id, enabled_only=True)
        picks = set(run.picks)
        if picks:
            cases = [case for case in cases if any((case.id, device) in picks for device in run.devices)]
        shutil.rmtree(self.shots / str(run.id), ignore_errors=True)  # pictures of an older run with the same id
        jobs = [(case, device, studio.add_result(run.id, case.id, device)) for device in run.devices for case in cases
                if (not picks or (case.id, device) in picks) and (case.kind != "permission" or device == run.devices[0])]  # the same on every screen
        studio.set_run_state(run.id, "running")
        self.live.begin(run.id)
        studio.say(project.id, "start", f"Run {run.number} started: {len(cases)} {'failed ' if picks else ''}test cases on {', '.join(run.devices)}.", run.id)
        passed_everywhere: dict[int, bool] = {case.id: True for case in cases}
        try:
            with self._open(project) as browse:
                self._watch(browse, run.id)
                for case, device, result in jobs:
                    if self.should_stop(run.id):
                        raise RunStopped
                    if (case.changes_data or any(s.get("do") == "login" for s in case.steps)) and not project.may_change:
                        studio.finish_result(result.id, "skipped", "Not run: this case sends a form, and sending forms is off "
                                             "for this app (it was not confirmed as yours).", 0, 0)
                        passed_everywhere[case.id] = False
                        continue
                    try:
                        state = self._one(browse, project, run, case, device, result.id)
                    except self.FATAL:
                        raise
                    except Exception as err:  # noqa: BLE001 - one broken case must not stop the run
                        state = "failed"
                        studio.finish_result(result.id, "blocked", f"QA Bot could not run this case: {err or type(err).__name__}", 0, 0)
                        studio.say(project.id, "fail", f"{case.code} could not be run: {err or type(err).__name__}", run.id)
                    passed_everywhere[case.id] = passed_everywhere[case.id] and state == "passed"
        except RunStopped:
            for _case, _device, result in jobs:
                if studio.result(result.id).state in ("waiting", "running"):
                    studio.finish_result(result.id, "skipped", "Not run: the run was stopped.", 0, 0)
            studio.set_run_state(run.id, "stopped", "Stopped by you.")
            studio.say(project.id, "stop", "The run was stopped. The results so far are kept.", run.id)
            return
        except self.FATAL as err:
            studio.set_run_state(run.id, "failed", str(err))
            studio.say(project.id, "fail", f"{self.FATAL_WORDS}: {err}", run.id)
            return
        finally:
            self.live.end(run.id)
        for case in cases:
            if passed_everywhere.get(case.id):
                for check in case.checks:
                    closed = studio.close_fixed(project.id, fingerprint(case, check["check"]), run.id)
                    if closed is not None:
                        studio.say(project.id, "pass", f"{closed.code} is fixed: {case.code} passes again. It was closed.", run.id)
        counts = studio.counts(run.id)
        studio.set_run_state(run.id, "done")
        studio.say(project.id, "done", f"Run {run.number} is done: {counts['passed']} passed, {counts['failed']} failed, "
                   f"{counts['skipped']} not run.", run.id)

    def _open(self, project: Project) -> Any:
        """What the cases of a run share: here one browser for the whole run."""
        return self._factory(project.url)

    def _watch(self, browse: Any, run_id: int) -> None:
        """Send the screen of the browser to the live view while the run works."""
        if not isinstance(browse, Browse):
            return
        live = self.live
        try:
            browse.watch(lambda jpeg: live.frame(run_id, jpeg), lambda x, y, w, h: live.click(run_id, x, y, w, h),
                         lambda url: live.address(run_id, url))
        except devtools.BrowserError:
            pass  # no live pictures: the pictures of the steps are still saved

    # ------------------------------------------------------------- one case

    def _one(self, browse: Browse, project: Project, run: Run, case: Case, device: str, result_id: int) -> str:
        studio = self.studio
        started = time.monotonic()
        studio.set_result_state(result_id, "running")
        studio.say(project.id, "case", f"{case.code} on {device}: {case.title}", run.id)
        outcome = self._attempt(browse, project, run, case, device, result_id)
        tries = 1
        if outcome.blocked:
            studio.finish_result(result_id, "blocked", outcome.actual, _ms(started), tries, outcome.evidence)
            studio.say(project.id, "fail", f"{case.code} is blocked: {short(outcome.actual, 160)}", run.id)
            return "blocked"
        if not outcome.ok:
            studio.say(project.id, "retry", f"{case.code} failed: {short(outcome.actual, 120)} Running it again to be sure.", run.id)
            self._sessions.clear()  # the second try is with a login of its own
            second = self._attempt(browse, project, run, case, device, result_id)
            tries = 2
            if second.blocked:
                studio.finish_result(result_id, "blocked", second.actual, _ms(started), tries, second.evidence)
                studio.say(project.id, "fail", f"{case.code} is blocked: {short(second.actual, 160)}", run.id)
                return "blocked"
            if second.ok:
                note = f"Passed on the second try. The first try failed: {outcome.actual}"
                studio.finish_result(result_id, "passed", note, _ms(started), tries, {**second.evidence, "flaky": True})
                studio.say(project.id, "flaky", f"{case.code} passed on the second try. It is marked as flaky.", run.id)
                return "passed"
            outcome = second
        if outcome.ok:
            studio.finish_result(result_id, "passed", outcome.actual, _ms(started), tries, outcome.evidence)
            studio.say(project.id, "pass", f"{case.code} passed.", run.id)
            return "passed"
        severity = "high" if outcome.failed_check in self.SEVERE else case.priority
        bug, new = studio.file_bug(project.id, title=bug_title(case, outcome.failed_check, outcome.actual), severity=severity,
                                   case_id=case.id, run_id=run.id, device=device, expected=case.expected,
                                   actual=outcome.actual, fingerprint=fingerprint(case, outcome.failed_check))
        studio.finish_result(result_id, "failed", outcome.actual, _ms(started), tries, outcome.evidence, bug.id)
        if new:
            studio.say(project.id, "bug", f"Bug {bug.code} ({bug.severity}): {bug.title}", run.id)
        else:
            studio.say(project.id, "bug", f"{case.code} failed again: it is {bug.code}.", run.id)
        return "failed"

    def _save(self, run: Run, result_id: int, n: int, picture: bytes) -> str:
        if not picture:
            return ""
        folder = self.shots / str(run.id)
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{result_id}-{n}.jpg"
        (folder / name).write_bytes(picture)
        return f"{run.id}/{name}"

    def _attempt(self, browse: Browse, project: Project, run: Run, case: Case, device: str, result_id: int) -> Outcome:
        studio = self.studio
        studio.clear_steps(result_id)
        self.live.new_case(run.id)
        browse.use_device(device)
        browse.fresh()
        if case.kind == "permission":
            browse.clear_cache()  # a file kept for the main user is no answer to the second one
        browse.mark()
        before: dict[str, Any] | None = None
        sent_before = docs_before = 0
        last = 0
        login: dict[str, Any] | None = None
        kept = False  # logged in with the session of an earlier case, which the app may have ended
        number = int(time.time())
        for n, step in enumerate(case.steps, start=1):
            if step.get("do") == "fill":
                step = {**step, "value": plan.fresh(str(step.get("value", "")), number)}
            last = n
            text = describe(step)
            self.live.doing(run.id, text if step.get("do") != "secret" else "Type the test password")
            try:
                action = step.get("do")
                if action == "login":
                    session = self._sessions.get(str(step.get("as", "")))
                    login, kept = step, session is not None
                    if session is not None:
                        browse.restore(session)
                        studio.add_step(result_id, n, f"{text} (the login of this run is used again)", "done", "")
                        continue
                    self._log_in(browse, project, step)
                elif action == "open":
                    browse.goto(str(step["url"]))
                    if login is not None:
                        browse.wait_until_quiet()
                        if kept and inside.login_shown(browse, login):
                            browse.fresh()
                            self._log_in(browse, project, login)
                            browse.goto(str(step["url"]))
                            browse.wait_until_quiet()
                        if inside.login_shown(browse, login) and case.kind != "permission":  # there it is a good answer
                            raise inside.LoginProblem("The app shows the login form again when this page is opened, right after a login that worked.")
                elif action == "fill":
                    browse.fill(str(step["sel"]), str(step.get("value", "")))
                elif action == "secret":
                    browse.fill(str(step["sel"]), project.login_secret)
                elif action == "choose":
                    browse.choose(str(step["sel"]), str(step.get("value", "")))
                elif action in ("tick", "click"):
                    if action == "click":
                        before = browse.state()
                        browse._pump()
                        sent_before = len(browse.traffic.sent)
                        docs_before = len(browse.traffic.documents)
                    note = browse.click(str(step["sel"]))
                    if note:
                        text = f"{text} ({note})"
                else:
                    raise StepProblem(f"The step {action!r} is not known.")
            except inside.LoginProblem as problem:
                picture = self._safe_picture(browse)
                studio.add_step(result_id, n, f"{text}: {problem}", "failed", self._save(run, result_id, n, picture))
                return Outcome(False, f"This page is behind the login. {problem}", "login", self._evidence(browse), blocked=True)
            except StepProblem as problem:
                picture = self._safe_picture(browse)
                studio.add_step(result_id, n, f"{text}: {problem}", "failed", self._save(run, result_id, n, picture))
                if isinstance(problem, NotShown) and case.source == "ai" and device != "desktop":
                    # The model wrote the case from the desktop page. Many apps hide a part of it on a small screen on purpose.
                    return Outcome(False, f"{text}: it is not shown on the {device}, so this case could not be tried there. "
                                   "Look if the app hides it on purpose.", "step", self._evidence(browse), blocked=True)
                return Outcome(False, f"{text}: {problem}", "step", self._evidence(browse))
            studio.add_step(result_id, n, text, "done", self._save(run, result_id, n, self._safe_picture(browse)))
        browse._pump(0.2)
        self.live.doing(run.id, f"Check: {case.expected}")
        state = browse.state()
        failures: list[tuple[str, str]] = []
        notes: list[str] = []
        for check in case.checks:
            try:
                ok, actual = self._check(check, browse, state, before, sent_before, docs_before, login)
            except StepProblem as problem:
                ok, actual = False, f"The check could not be done: {problem}"
            if not ok:
                failures.append((str(check.get("check")), actual))
            elif actual:
                notes.append(actual)
        picture = self._save(run, result_id, last + 1, self._safe_picture(browse))
        if failures:
            studio.add_step(result_id, last + 1, f"Check: {case.expected}", "failed", picture)
            return Outcome(False, " ".join(actual for _check, actual in failures), failures[0][0], self._evidence(browse))
        studio.add_step(result_id, last + 1, f"Check: {case.expected}", "passed", picture)
        return Outcome(True, " ".join(notes) or "As expected.", evidence=self._evidence(browse))

    def _log_in(self, browse: Browse, project: Project, step: dict[str, Any]) -> None:
        """A real login. When it fails twice, no other case of this run tries: too many tries lock an account."""
        account = str(step.get("as", ""))
        secret = project.other_secret if account == access.OTHER else project.login_secret
        if account in self._no_login:
            raise inside.LoginProblem(self._no_login[account])
        self._sessions.pop(account, None)
        try:
            self._sessions[account] = inside.log_in(browse, step, secret)
        except inside.LoginProblem:
            browse.fresh()
            try:
                self._sessions[account] = inside.log_in(browse, step, secret)
            except inside.LoginProblem as problem:
                self._no_login[account] = str(problem)
                raise
        browse.mark()  # what the login page did is not a result of this case

    @staticmethod
    def _safe_picture(browse: Browse) -> bytes:
        try:
            return browse.picture()
        except devtools.BrowserError:
            return b""

    @staticmethod
    def _evidence(browse: Browse) -> dict[str, Any]:
        traffic = browse.traffic
        return {
            "url": "",
            "script_errors": traffic.script_errors[:10],
            "failed_files": traffic.failed[:10],
            "sent": traffic.sent[-10:],
            "answers": [f"{name} → {status}" for name, status in traffic.answers[-12:]],
            "blocked": browse.guard.blocked[-10:],
        }

    # ---------------------------------------------------------------- checks

    def _check(self, check: dict[str, Any], browse: Browse, state: dict[str, Any], before: dict[str, Any] | None,
               sent_before: int, docs_before: int = 0, login: dict[str, Any] | None = None) -> tuple[bool, str]:
        """(passed, the actual result in words)."""
        name = check.get("check")
        traffic = browse.traffic
        if name == "opens":
            status = traffic.documents[-1][1] if traffic.documents else 200
            if str(state.get("url", "")).startswith("chrome-error://") or status >= 400:
                return False, f"The page answered with status {status}." if status >= 400 else "The page could not be opened."
            heading = str(browse.evaluate(_HEADING_JS) or "")
            if says_not_found(heading):
                return False, f"The app links to this address, but the page says “{heading[:60]}”."
            return True, ""
        if name == "no_script_errors":
            if traffic.script_errors:
                return False, f"Script error: {traffic.script_errors[0]}" + (f" (and {len(traffic.script_errors) - 1} more)" if len(traffic.script_errors) > 1 else "")
            return True, ""
        if name == "no_broken_files":
            if traffic.failed:
                return False, f"{len(traffic.failed)} file{'s' if len(traffic.failed) > 1 else ''} could not be loaded: {traffic.failed[0]}"
            return True, ""
        if name == "fits_screen":
            width, screen = int(state.get("width", 0)), int(state.get("screen", 0))
            if screen and width > screen + 4:
                return False, f"The page is {width} px wide on a {screen} px screen, so it scrolls sideways."
            return True, ""
        if name == "links_ok":
            broken = [(url, status) for url, status in browse.same_site_links() if status == 0 or status >= 400]
            if broken:
                url, status = broken[0]
                return False, f"{len(broken)} broken link{'s' if len(broken) > 1 else ''}: {url} answers {status or 'nothing'}."
            return True, ""
        if name == "images_alt":
            missing = browse.snapshot().get("noAlt") or []
            if missing:
                return False, f"{len(missing)} picture{'s have' if len(missing) > 1 else ' has'} no alt text, for example {short(str(missing[0]), 80)}."
            return True, ""
        if name == "fields_labelled":
            missing = browse.snapshot().get("unlabelled") or []
            if missing:
                return False, f"{len(missing)} field{'s have' if len(missing) > 1 else ' has'} no label, for example {short(str(missing[0]), 60)}."
            return True, ""
        if name == "fast":
            took, limit = int(state.get("loadMs", 0)), int(check.get("ms", 3000))
            if took and took > limit:
                return False, f"The page needed {took / 1000:.1f} seconds to load (the limit is {limit / 1000:.0f} seconds)."
            if not took:
                return True, ""
            return True, f"It loaded in {took} ms." if took < 1000 else f"It loaded in {took / 1000:.1f} s."
        if name == "max_length":
            value = browse.value_of(str(check["sel"]))
            limit = int(check["max"])
            if len(value) > limit:
                return False, f"{check.get('field', 'The field')} took {len(value)} characters (the limit is {limit})."
            return True, ""
        if name == "private" and login is not None:
            return access.check(browse, login, check, state)
        if name in ("accepted", "rejected"):
            return self._form_check(name, browse, state, before or {}, sent_before, docs_before)
        if name in ("logged_in", "not_logged_in"):
            visible = browse.evaluate("[...document.querySelectorAll('input[type=password]')].filter(e => e.offsetParent !== null).length")
            moved = before is not None and state.get("url") != before.get("url")
            logged_in = not visible or (moved and not visible)
            if name == "logged_in":
                return (True, "") if logged_in else (False, "The login form is still on the page after logging in.")
            return (False, "With a wrong password the login form went away: the user was logged in.") if not visible and moved else (True, "")
        if name == "text_visible":
            wanted = str(check.get("text", ""))
            found = wanted.lower() in str(state.get("text", "")).lower()
            return (True, "") if found else (False, f"The text “{short(wanted, 60)}” is not on the page.")
        if name == "text_absent":
            wanted = str(check.get("text", ""))
            found = wanted.lower() in str(state.get("text", "")).lower()
            return (False, f"The text “{short(wanted, 60)}” is on the page.") if found else (True, "")
        if name == "url_contains":
            wanted = str(check.get("text", ""))
            return (True, "") if wanted in str(state.get("url", "")) else (False, f"The address is {state.get('url')}, not one with “{wanted}”.")
        return False, f"The check {name!r} is not known."

    @staticmethod
    def _form_check(name: str, browse: Browse, state: dict[str, Any], before: dict[str, Any], sent_before: int,
                    docs_before: int) -> tuple[bool, str]:
        traffic = browse.traffic
        sent = traffic.sent[sent_before:]
        crashed = [(answer, status) for answer, status in traffic.answers if status >= 500]
        refused = [(answer, status) for answer, status in traffic.answers if 400 <= status < 500 and not answer.startswith("GET ")]
        old_text, new_text = str(before.get("text", "")), str(state.get("text", ""))
        new_words = len(_ERROR_WORDS.findall(new_text)) > len(_ERROR_WORDS.findall(old_text))
        alerts = [a for a in state.get("alerts") or [] if a not in (before.get("alerts") or [])]
        new_page = len(traffic.documents) > docs_before
        # On a new page, empty fields of a fresh form are not a sign of anything.
        invalid = [] if new_page else state.get("invalid") or []
        if name == "accepted" and _saved(sent, traffic.answers):
            # The server took the data, and the page cleared the form for the next one: its empty fields are no refusal.
            invalid = [field for field in invalid if field in (before.get("invalid") or [])]
        signs = bool(invalid or alerts or new_words or int(state.get("ariaInvalid", 0)) > int(before.get("ariaInvalid", 0)))
        moved = bool(before) and state.get("url") != before.get("url")
        if name == "rejected":
            if crashed:
                return False, f"The server crashed instead of refusing the data ({crashed[-1][0]} answered {crashed[-1][1]})."
            if signs or refused:
                message = alerts[0] if alerts else invalid[0] if invalid else "the page shows an error message"
                return True, "Refused: " + short(message, 120).rstrip(".") + "."
            if not sent and not moved:
                return True, "The form was not sent (no message was shown)."
            what = sent[-1] if sent else "the form"
            return False, f"The form was sent ({what}) and the page shows no error message."
        if crashed:
            return False, f"The server answered {crashed[-1][1]} (an error) to {crashed[-1][0]}."
        if traffic.script_errors:
            return False, f"Script error after sending: {traffic.script_errors[-1]}"
        if invalid:
            return False, f"The form refused valid data: {short(invalid[0], 120)}."
        if alerts:
            return False, f"The page shows an error: {short(alerts[0], 120)}."
        if not sent and not moved and new_text == old_text:
            return False, "Nothing happened after sending: no request, no new page and no message."
        return True, ""


def _saved(sent: list[str], answers: list[tuple[str, int]]) -> bool:
    """Everything that was sent since the click was answered with a success. ``sent``: "POST /path"; ``answers``: "POST full address"."""
    got = []
    for answer, status in answers:
        verb, _, url = answer.partition(" ")
        if f"{verb} {urllib.parse.urlsplit(url).path or '/'}" in sent:
            got.append(status)
    return bool(got) and all(200 <= status < 300 for status in got)


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
