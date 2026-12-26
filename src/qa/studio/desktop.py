"""The AI QA engineer for desktop apps: Linux programs, and Windows programs in Wine.

Reading the app: start it in a fresh test machine and read its first screen, the list of
windows and the words on it (OCR). The plan: fixed QA rules for every desktop app (it
starts, fits the screen, keeps running, has a title, closes with its close button), one
case for every safe button of the first screen, and an empty-form case when the screen
has fields and a button that sends them. With fields: text is typed in each of them (the box is
next to its label or under it, and the typed text must be readable there), the form is sent with
good data and with a wrong email, and a very long text must not stop the app.

Running: every case in a new machine, with a picture after every step. The checks have
fixed meanings and code decides them.
"""

from __future__ import annotations

import difflib
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from typing import Any

from qa.lab.docker import LabError
from qa.lab.machines import TEMPLATES, Template
from qa.lab.screen import Line, Look, Machine
from qa.studio.db import Case, Project, Run, Studio
from qa.studio.live import LiveScreen
from qa.studio.plan import NEW_NAME, Draft, valid_value
from qa.studio.run import _ERROR_WORDS, Outcome, Runner, describe, short

MAIN = "screen:main"
# Labels of buttons that are safe to click on the first screen (they do not delete or end anything).
BUTTONS = {
    "ok", "save", "send", "submit", "apply", "add", "search", "find", "next", "back", "help", "about", "open", "new",
    "login", "log in", "sign in", "register", "cancel", "clear", "reset", "refresh", "calculate", "start", "run",
    "settings", "options", "preferences", "print", "export", "import", "edit", "view", "file", "tools", "show", "load",
}
SUBMITS = ("save", "send", "submit", "ok", "add", "login", "log in", "sign in", "register", "search", "apply", "calculate", "create")
FIELD_LABEL = re.compile(
    r"^(full name|first name|last name|name|e-?mail(?: address)?|user ?name|login|password|phone|mobile|address|city|"
    r"country|age|title|message|comment|subject|amount|quantity|price|date|note|description)\s*:?$", re.I)
ERROR_TITLE = re.compile(r"error|exception|crash|traceback|not responding|fatal|unhandled|failure", re.I)


LONG = "long text " * 30  # 300 letters


class MachineError(LabError):
    """A test machine could not be started: the run cannot go on."""


def app_file(folder: Path, project: Project) -> Path:
    """Where the app file of a desktop project is kept."""
    return folder / "apps" / str(project.id) / project.url.removeprefix("app:")


def template_of(project: Project) -> Template:
    return TEMPLATES[project.kind]


def _plain(text: str) -> str:
    return re.sub(r"[^\w ]+", " ", text.lower()).strip()


def buttons(look: Look) -> list[str]:
    """The labels on the first screen that look like safe buttons (a line of their own)."""
    found: list[str] = []
    for line in look.lines():
        words = _plain(line.text)
        if words in BUTTONS and line.text.strip(" .:…") not in found:
            found.append(line.text.strip(" .:…"))
    return found[:8]


def fields(look: Look) -> list[str]:
    return [line.text.strip() for line in look.lines() if FIELD_LABEL.match(line.text.strip())][:10]


def value_for(label: str) -> str:
    """What a person types in a field with this label."""
    if re.search(r"e-?mail", label, re.I):
        return "qa.tester@example.com"
    if re.search(r"^(age|amount|quantity|price)", label, re.I):
        return "25"
    value = valid_value({"tag": "input", "type": "password" if re.search("password", label, re.I) else "date" if re.match("date", label, re.I) else "text",
                         "label": label})[1]
    return "Test value" if value == NEW_NAME else value


def _like(a: str, b: str) -> bool:
    """The same text, as far as the OCR can tell."""
    a, b = re.sub(r"\W", "", a.lower()), re.sub(r"\W", "", b.lower())
    return bool(a and b) and (a in b or difflib.SequenceMatcher(None, a, b).ratio() >= 0.7)


def _words(line: Line) -> str:
    """The words of a line without OCR noise: marks without a letter, and short words the OCR is unsure of."""
    kept = [w.text for w in line.words if re.search(r"[A-Za-z0-9]", w.text) and not (len(w.text) <= 2 and w.conf < 80)]
    return " ".join(kept)


def first_screen(look: Look) -> dict[str, Any]:
    """What is kept of the first screen (shown on the page "Screens read")."""
    window = look.main_window()
    return {
        "kind": "desktop",
        "screen": list(look.screen),
        "windows": [w.model_dump() for w in look.windows],
        "title": window.title if window else "",
        "lines": [line.text for line in look.lines()][:200],
        "buttons": buttons(look),
        "fields": fields(look),
    }


def desktop_cases(look: Look | None, name: str, template: Template) -> list[Draft]:
    """The test cases of the fixed QA rules for a desktop app."""
    wait = {"check": "window_shown", "s": template.first_window_s}
    own = {**wait, "own": True}  # the start case owns the bug "does not start"; the others are blocked by it
    size = f"{template.width} × {template.height}"
    drafts = [
        Draft("Start", f"{name} starts and shows a window", "positive", "high", MAIN, [],
              [own, {"check": "no_error_window"}],
              f"A window of the app opens within {template.first_window_s} seconds, with no error message."),
        Draft("Window", f"{name} fits the screen", "layout", "medium", MAIN, [], [wait, {"check": "fits_screen"}],
              f"The whole window fits a {size} screen."),
        Draft("Start", f"{name} keeps running for 15 seconds", "positive", "high", MAIN, [{"do": "wait", "s": 15}],
              [wait, {"check": "still_running"}, {"check": "no_error_window"}],
              "The app still runs after 15 seconds and shows no error window."),
        Draft("Window", f"The window of {name} has a title", "access", "low", MAIN, [], [wait, {"check": "window_title"}],
              "The window has a real title, so people and screen readers can tell it apart."),
    ]
    if look is not None:
        found = buttons(look)
        for label in found:
            drafts.append(Draft("Buttons", f"Click “{label}”: {name} keeps running", "positive", "medium", MAIN,
                                [{"do": "click_text", "text": label}],
                                [wait, {"check": "still_running"}, {"check": "no_error_window"}],
                                "The app does what the button says and keeps running, with no error window."))
        submit = next((label for label in found if _plain(label) in SUBMITS), "")
        if submit and fields(look):
            drafts.append(Draft("Form", f"“{submit}” with every field empty is refused", "negative", "medium", MAIN,
                                [{"do": "click_text", "text": submit}],
                                [wait, {"check": "rejected"}, {"check": "still_running"}],
                                "The app shows a message about the empty fields and does not take the form.",
                                test_data="every field empty"))
        labels = fields(look)
        if labels:
            drafts += _typing_cases(name, labels, submit, wait)
    drafts.append(Draft("Window", f"{name} closes with the close button", "positive", "medium", MAIN, [{"do": "close"}],
                        [wait, {"check": "closed"}], "The window closes without an error (it may first ask to save)."))
    return drafts


def _typing_cases(name: str, labels: list[str], submit: str, wait: dict[str, Any]) -> list[Draft]:
    def typing(**other: str) -> tuple[list[dict[str, Any]], str]:
        values = {label: other.get(label, value_for(label)) for label in labels}
        return ([{"do": "type_in", "text": label, "field": label.strip(" :"), "value": value} for label, value in values.items()],
                "; ".join(f"{label.strip(' :')} = {value}" for label, value in values.items()))
    alive = [{"check": "still_running"}, {"check": "no_error_window"}]
    steps, data = typing()
    first = labels[0].strip(" :")
    found = [
        Draft("Form", "Every field takes text", "positive", "high", MAIN, steps, [wait, *alive], "The typed text is shown in each field.", data),
        Draft("Form", f"A very long text in {first}: {name} keeps running", "boundary", "medium", MAIN,
              [{"do": "type_in", "text": labels[0], "field": first, "value": LONG, "unread": True}], [wait, *alive],
              "The app cuts the text or takes it, and keeps running.", f"{first} = 300 letters"),
    ]
    if submit:
        click = {"do": "click_text", "text": submit}
        found.append(Draft("Form", f"“{submit}” with valid data", "positive", "high", MAIN, [*steps, click], [wait, {"check": "accepted"}, *alive],
                           "The app takes the form and shows no error message.", data))
        email = next((label for label in labels if re.search(r"e-?mail", label, re.I)), "")
        if email:
            wrong, data = typing(**{email: "not-an-email"})
            found.append(Draft("Form", f"“{submit}” with a wrong email is refused", "negative", "medium", MAIN, [*wrong, click],
                               [wait, {"check": "rejected"}, {"check": "still_running"}], "The app says that the email is wrong.", data))
    return found


# --------------------------------------------------------------------------
# Running
# --------------------------------------------------------------------------


class DesktopRunner(Runner):
    FATAL = (MachineError,)
    FATAL_WORDS = "The test machine could not be used"

    def __init__(self, studio: Studio, shots: Path, *, machine: Callable[[Project], AbstractContextManager[Machine]],
                 should_stop: Callable[[int], bool] = lambda _run: False, sleep: Callable[[float], None] = time.sleep,
                 live: LiveScreen | None = None, live_every_s: float = 0.6) -> None:
        super().__init__(studio, shots, should_stop=should_stop, live=live)
        self._machine = machine
        self._sleep = sleep
        self._live_every_s = live_every_s
        self._run_id = 0

    @contextmanager
    def _pictures(self, machine: Machine, run_id: int) -> Iterator[None]:
        """Pictures of the screen of the machine for the live view, a few times a second, while a case works."""
        stop = threading.Event()

        def feed() -> None:
            while not stop.is_set():
                try:
                    picture = machine.picture()
                except Exception:  # noqa: BLE001 - the live view must never break a case
                    picture = b""
                if picture:
                    self.live.frame(run_id, picture)
                stop.wait(self._live_every_s)
        thread = threading.Thread(target=feed, name="live-pictures", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=5)

    def _open(self, project: Project) -> Any:
        return nullcontext(None)  # every case gets its own machine

    @contextmanager
    def _fresh(self, project: Project) -> Iterator[Machine]:
        try:
            handle = self._machine(project)
            machine = handle.__enter__()
        except LabError as err:
            raise MachineError(str(err)) from err
        try:
            yield machine
        finally:
            handle.__exit__(None, None, None)

    def _attempt(self, _browse: Any, project: Project, run: Run, case: Case, device: str, result_id: int) -> Outcome:
        studio = self.studio
        studio.clear_steps(result_id)
        template = template_of(project)
        self._run_id = run.id
        self.live.new_case(run.id)
        self.live.address(run.id, f"{project.url.removeprefix('app:')} · {template.title} test machine")
        self.live.doing(run.id, f"Start {project.name} in a fresh test machine")
        with self._fresh(project) as machine, self._pictures(machine, run.id):
            first = machine.wait_for_window(template.first_window_s)
            picture = self._save(run, result_id, 1, machine.picture())
            if first is None:
                log = machine.log()
                actual = f"The app showed no window within {template.first_window_s} seconds" + \
                    ("." if machine.alive() else ", and it is no longer running.") + \
                    (f" The app wrote: {short(log.splitlines()[-1], 200)}" if log else "")
                studio.add_step(result_id, 1, f"Start {project.name}", "failed", picture)
                owner = any(check.get("own") for check in case.checks)
                if not owner:
                    actual = "Blocked: the app does not start, so this case cannot be tried. " + actual
                return Outcome(False, actual, "window_shown", self._evidence_of(machine, None, log), blocked=not owner)
            studio.add_step(result_id, 1, f"Start {project.name}", "done", picture)
            current: Look | None = first
            typed: list[str] = []
            n = 1
            for n, step in enumerate(case.steps, start=2):
                text = describe(step)
                self.live.doing(run.id, text)
                try:
                    current = self._do(machine, step, current, typed)
                except (LabError, StepFailed) as problem:
                    studio.add_step(result_id, n, f"{text}: {problem}", "failed", self._save(run, result_id, n, machine.picture()))
                    return Outcome(False, f"{text}: {problem}", "step", self._evidence_of(machine, current, machine.log()),
                                   blocked=isinstance(problem, FieldNotFound))
                studio.add_step(result_id, n, text, "done", self._save(run, result_id, n, machine.picture()))
            self.live.doing(run.id, f"Check: {case.expected}")
            after = machine.look()
            failures: list[tuple[str, str]] = []
            notes: list[str] = []
            for check in case.checks:
                ok, actual = self._check_desktop(str(check.get("check")), machine, template, first, after, typed)
                if not ok:
                    failures.append((str(check.get("check")), actual))
                elif actual:
                    notes.append(actual)
            picture = self._save(run, result_id, n + 1, machine.picture())
            log = machine.log() if failures else ""
            evidence = self._evidence_of(machine, after, log)
        if failures:
            studio.add_step(result_id, n + 1, f"Check: {case.expected}", "failed", picture)
            return Outcome(False, " ".join(actual for _check, actual in failures), failures[0][0], evidence)
        studio.add_step(result_id, n + 1, f"Check: {case.expected}", "passed", picture)
        return Outcome(True, " ".join(notes) or "As expected.", evidence=evidence)

    def _do(self, machine: Machine, step: dict[str, Any], current: Look | None, typed: list[str]) -> Look | None:
        """Do one step. The screen as it is known afterwards (None: it may have changed)."""
        action = step.get("do")
        if action == "wait":
            self._sleep(min(float(step.get("s", 1)), 60.0))
            return current
        if action == "click_text":
            look = current or machine.look()
            box = look.find(str(step.get("text", "")))
            if box is None:
                raise StepFailed(f"“{short(str(step.get('text')), 60)}” is not on the screen.")
            self.live.click(self._run_id, box.center[0], box.center[1], machine.template.width, machine.template.height)
            machine.click(*box.center)
            return None
        if action == "type_in":
            return self._type_in(machine, step, current or machine.look(), typed)
        if action == "type":
            value = str(step.get("value", ""))
            machine.type(value)
            typed.append(value)
            return None
        if action == "key":
            machine.key(str(step.get("keys", "")))
            return None
        if action == "close":
            window = (current or machine.windows()).main_window()
            if window is None:
                raise StepFailed("There is no window to close.")
            machine.close(window)
            return None
        raise StepFailed(f"The step {action!r} is not known.")

    def _type_in(self, machine: Machine, step: dict[str, Any], look: Look, typed: list[str]) -> Look | None:
        """Type in the field of a label. Its box is next to the label or under it: the typed text must be readable there."""
        label, value = str(step.get("text", "")), str(step.get("value", ""))
        box = look.find(label)
        if box is None:
            raise StepFailed(f"“{short(label, 60)}” is not on the screen.")
        typed.append(value)
        unread = bool(step.get("unread")) or re.search("password", label, re.I)  # a password shows dots
        for x, y in ((box.right + max(40, box.h * 2), box.center[1]), (box.x + max(30, box.w // 2), box.y + box.h * 3)):
            self.live.click(self._run_id, x, y, machine.template.width, machine.template.height)
            machine.click(x, y)
            machine.type(value)
            if unread:
                return None
            after = machine.look()
            if any(abs(line.box.center[1] - y) <= box.h * 1.5 and _like(value, line.text) for line in after.lines()):
                return after
        raise FieldNotFound("QA Bot could not see the typed text. It may not have found the box of this field.")

    def _check_desktop(self, name: str, machine: Machine, template: Template, first: Look, after: Look,
                       typed: list[str]) -> tuple[bool, str]:
        """(passed, the actual result in words)."""
        window = first.main_window()
        known = {w.id for w in first.windows}
        if name == "window_shown":
            return True, ""
        if name == "fits_screen":
            if window is None:
                return False, "The app has no window."
            width, height = first.screen if first.screen[0] else (template.width, template.height)
            if window.x < -2 or window.y < -2 or window.x + window.w > width + 2 or window.y + window.h > height + 2:
                return False, (f"The window is {window.w} × {window.h} px at {window.x}, {window.y}, on a {width} × {height} "
                               "screen, so part of it is off the screen.")
            return True, ""
        if name == "window_title":
            title = window.title.strip() if window else ""
            if not title:
                return False, "The window has no title."
            if title.lower() in ("tk", "untitled window", "form1"):
                return False, f"The window has no real title: it shows the default “{title}”."
            return True, f"The title is “{short(title, 80)}”."
        if name == "still_running":
            if not machine.running(after):
                log = machine.log()
                return False, "The app stopped: it no longer runs and its window is gone." + \
                    (f" The app wrote: {short(log.splitlines()[-1], 200)}" if log else "")
            return True, ""
        if name == "no_error_window":
            errors = [w for w in after.windows if w.id not in known and ERROR_TITLE.search(w.title)]
            if errors:
                said = after.window_text(errors[0])
                return False, f"An error window opened: “{short(errors[0].title, 80)}”" + (f": {short(said, 160)}" if said else ".")
            return True, ""
        if name in ("rejected", "accepted"):
            before_lines = {_plain(line.text) for line in first.lines()}
            before_words = {word for text in before_lines for word in text.split()}
            new = []
            for line in after.lines():
                rest = " ".join(w for w in _plain(line.text).split() if w not in before_words)  # "Name: Ann" is one line with its label
                if _plain(line.text) not in before_lines and rest and not any(_like(value, rest) or _plain(rest) in _plain(value) for value in typed):
                    new.append(_words(line))
            message = " ".join(text for text in new if text)
            if not machine.running(after):
                return False, "The app stopped when the form was sent."
            if name == "accepted":
                if _ERROR_WORDS.search(message):
                    return False, f"The app refused valid data: it showed “{short(message, 120)}”."
                return True, f"It showed “{short(message, 120)}”." if message else ""
            if _ERROR_WORDS.search(message):
                return True, f"Refused: {short(message, 120)}"
            if message:
                return False, f"The app took the form: it showed “{short(message, 120)}” and no error message."
            return True, "Nothing happened: the app did not take the form (it showed no message)."
        if name == "closed":
            errors = [w for w in after.windows if w.id not in known and ERROR_TITLE.search(w.title)]
            if errors:
                return False, f"An error window opened on closing: “{short(errors[0].title, 80)}”."
            still = window is not None and any(w.id == window.id for w in after.windows)
            asked = [w for w in after.windows if w.id not in known]
            if asked:
                return True, f"It asked first: “{short(after.window_text(asked[0]) or asked[0].title, 120)}”."
            if still:
                return False, "The window is still open after its close button was used."
            return True, "" if not machine.alive() else "The window closed; the app still runs in the background."
        return False, f"The check {name!r} is not known."

    @staticmethod
    def _evidence_of(machine: Machine, look: Look | None, log: str) -> dict[str, Any]:
        return {
            "machine": f"{machine.template.title}, {machine.template.width} × {machine.template.height}, no network",
            "windows": [f"{w.title or '(no title)'}: {w.w} × {w.h} at {w.x}, {w.y}" for w in (look.windows if look else [])][:10],
            "screen_text": (look.text().splitlines() if look else [])[:40],
            "log": log.splitlines()[-15:] if log else [],
        }


class StepFailed(Exception):
    """A step of a desktop case could not be done."""


class FieldNotFound(StepFailed):
    """QA Bot did not find the box of a field. That says nothing about the app."""


# --------------------------------------------------------------------------
# Reading the app
# --------------------------------------------------------------------------


def read_app(studio: Studio, project: Project, machine: Callable[[Project], AbstractContextManager[Machine]],
             shots: Path, say: Callable[[str], None]) -> list[Draft]:
    """Start the app once, keep its first screen and picture, and write the rule cases."""
    template = template_of(project)
    say(f"Starting {project.url.removeprefix('app:')} in a fresh {template.title} test machine (no network).")
    with machine(project) as box:
        look = box.wait_for_window(template.first_window_s)
        picture = box.picture()
        log = box.log()
    studio.clear_pages(project.id)
    if look is None:
        say(f"The app showed no window within {template.first_window_s} seconds."
            + (f" It wrote: {short(log.splitlines()[-1], 200)}" if log else ""))
        studio.save_page(project.id, MAIN, "", {"kind": "desktop", "lines": [], "buttons": [], "fields": [], "windows": [], "log": log[-2000:]})
    else:
        data = first_screen(look)
        studio.save_page(project.id, MAIN, data["title"], data)
        say(f"The app opened “{short(data['title'] or '(no title)', 80)}”. QA Bot read {len(data['lines'])} lines of text, "
            f"{len(data['buttons'])} buttons and {len(data['fields'])} fields.")
    if picture:
        folder = shots / "apps"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{project.id}.jpg").write_bytes(picture)
    return desktop_cases(look, project.name, template)
