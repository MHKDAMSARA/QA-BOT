"""The AI QA engineer for Android apps (.apk): on a real phone, the emulator or redroid, through adb.

Reading the app: install it, open it and read its first screen as the UI tree of Android
(every text, field and button with its place). The plan: fixed QA rules for every Android
app (it opens, keeps running, every button has a label for TalkBack, touch targets are at
least 48 dp, the Back button works), one case for every button of the first screen, and
an empty-form case when the screen has fields and a button that sends them.

Running: before every case the data of the app is cleared, so each case starts like a
fresh install. Then the steps, a picture after each, and checks decided by code (the crash
log of Android, the app on the screen, the texts of the screen).
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from qa.lab.android import CRASH_WORDS, Adb, AndroidError, Device, Node, Phone, Screen, apk_package, get_platform_tools
from qa.studio.db import Case, Project, Run, Studio
from qa.studio.desktop import SUBMITS, MachineError, StepFailed, app_file
from qa.studio.live import LiveScreen
from qa.studio.plan import Draft
from qa.studio.run import _ERROR_WORDS, Outcome, Runner, describe, short

MAIN = "screen:main"
CONFIG = "android.json"
OPEN_S = 25
DANGEROUS = re.compile(r"delete|remove|uninstall|log ?out|sign ?out|pay|buy|purchase|call|send money|transfer|reset|erase|quit|exit", re.I)


class DeviceError(MachineError):
    """The Android device cannot be used now (none connected, locked, not allowed)."""


# --------------------------------------------------------------------------
# The phone of a project
# --------------------------------------------------------------------------


def config_path(folder: Path, project: Project) -> Path:
    return app_file(folder, project).parent / CONFIG


def load_config(folder: Path, project: Project) -> dict[str, Any]:
    try:
        data = json.loads(config_path(folder, project).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_config(folder: Path, project: Project, data: dict[str, Any]) -> None:
    path = config_path(folder, project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")


class AndroidLab:
    """The Android devices of this machine, through adb."""

    def __init__(self, adb: Adb | None = None, *, cache_s: float = 5.0) -> None:
        self.adb = adb or Adb()
        self._cache_s = cache_s
        self._checked: tuple[float, dict[str, Any]] | None = None

    def check(self, fresh: bool = False) -> dict[str, Any]:
        if not fresh and self._checked is not None and time.monotonic() - self._checked[0] < self._cache_s:
            return self._checked[1]
        found = self.adb.found()
        devices = self.adb.devices() if found else []
        listed = []
        for d in devices:
            entry = {"serial": d.serial, "state": d.state, "model": d.model, "android": ""}
            if d.state == "device":
                try:
                    phone = self.phone(d.serial)
                    entry["android"] = phone.shell("getprop", "ro.build.version.release", timeout=10).strip()
                    entry["model"] = phone.shell("getprop", "ro.product.model", timeout=10).strip() or d.model
                except AndroidError:
                    pass
            listed.append(entry)
        result = {"adb": self.adb.exe if found else "", "devices": listed}
        self._checked = (time.monotonic(), result)
        return result

    def get_tools(self) -> str:
        """Download adb from Google into the folder of the hub, and use it."""
        path = get_platform_tools()
        self.adb = Adb(exe=path)
        self._checked = None
        return path

    def pair(self, address: str, code: str) -> str:
        self._checked = None
        return self.adb.pair(address, code)

    def connect(self, address: str) -> str:
        self._checked = None
        return self.adb.connect(address)

    def disconnect(self, serial: str) -> None:
        self._checked = None
        self.adb.disconnect(serial)

    def pick(self, wanted: str = "") -> Device:
        if not self.adb.found():
            raise DeviceError("adb (Android platform-tools) is not installed on this machine.")
        devices = self.adb.devices()
        ready = [d for d in devices if d.state == "device"]
        if wanted:
            ready = [d for d in ready if d.serial == wanted] or ready
        if not ready:
            waiting = [d for d in devices if d.state == "unauthorized"]
            if waiting:
                raise DeviceError("The phone asks to allow USB debugging: unlock it and tap Allow.")
            raise DeviceError("No Android device is connected. Connect the phone with USB debugging on.")
        return ready[0]

    def phone(self, serial: str) -> Phone:
        return Phone(self.adb, serial)


def describe_device(info: dict[str, str]) -> str:
    return f"{info.get('maker', '').title()} {info.get('model', '')}, Android {info.get('release', '?')} (API {info.get('sdk', '?')})".strip()


# --------------------------------------------------------------------------
# The plan
# --------------------------------------------------------------------------


def buttons(screen: Screen, package: str) -> list[str]:
    """The labels of the safe buttons of the app on the screen (not the ones that delete, pay or end something)."""
    found: list[str] = []
    for node in screen.of(package):
        label = node.label.strip()
        if node.clickable and node.enabled and not node.editable and label and len(label) <= 40 and not DANGEROUS.search(label) \
                and label not in found:
            found.append(label)
    return found[:8]


def fields(screen: Screen, package: str) -> list[str]:
    return [n.label or n.rid.rsplit("/", 1)[-1] for n in screen.of(package) if n.editable][:10]


def first_screen(screen: Screen, package: str, device: dict[str, str]) -> dict[str, Any]:
    return {"kind": "android", "package": package, "device": describe_device(device), "title": package,
            "lines": screen.texts(package)[:200], "buttons": buttons(screen, package), "fields": fields(screen, package),
            "windows": [], "size": [screen.width, screen.height]}


def android_cases(screen: Screen | None, package: str, name: str) -> list[Draft]:
    opens = {"check": "app_opens", "s": OPEN_S}
    own = {**opens, "own": True}
    drafts = [
        Draft("Start", f"{name} installs and opens", "positive", "high", MAIN, [], [own, {"check": "no_crash"}],
              f"The app opens within {OPEN_S} seconds after a fresh install, with no crash."),
        Draft("Start", f"{name} keeps running for 15 seconds", "positive", "high", MAIN, [{"do": "wait", "s": 15}],
              [opens, {"check": "still_running"}, {"check": "no_crash"}], "The app is still on the screen after 15 seconds, with no crash."),
        Draft("Accessibility", f"Buttons of {name} have a label for TalkBack", "access", "medium", MAIN, [], [opens, {"check": "labels"}],
              "Every button has a text or a content description, so TalkBack can say what it does."),
        Draft("Accessibility", f"Touch targets of {name} are at least 48 dp", "access", "low", MAIN, [], [opens, {"check": "touch_targets"}],
              "Every button is at least 48 × 48 dp, the size Android asks for, so it is easy to tap."),
    ]
    if screen is not None:
        found = buttons(screen, package)
        for label in found:
            drafts.append(Draft("Buttons", f"Tap “{label}”: {name} keeps running", "positive", "medium", MAIN,
                                [{"do": "tap_text", "text": label}], [opens, {"check": "still_running"}, {"check": "no_crash"}],
                                "The app does what the button says and keeps running, with no crash."))
        submit = next((label for label in found if label.lower() in SUBMITS), "")
        if submit and fields(screen, package):
            drafts.append(Draft("Form", f"“{submit}” with every field empty is refused", "negative", "medium", MAIN,
                                [{"do": "tap_text", "text": submit}], [opens, {"check": "rejected"}, {"check": "still_running"}],
                                "The app shows a message about the empty fields and does not take the form.", test_data="every field empty"))
    drafts.append(Draft("Navigation", f"The Back button works in {name}", "positive", "medium", MAIN, [{"do": "key", "keys": "KEYCODE_BACK"}],
                        [opens, {"check": "no_crash"}], "Back leaves the screen (or the app) without a crash."))
    return drafts


# --------------------------------------------------------------------------
# Reading the app
# --------------------------------------------------------------------------


def ready_phone(lab: AndroidLab, folder: Path, project: Project, say: Callable[[str], None]) -> tuple[Phone, str, dict[str, Any]]:
    """The phone of the project with the app installed, or an error that says what to do."""
    config = load_config(folder, project)
    apk = app_file(folder, project)
    try:
        package = apk_package(apk)
        device = lab.pick(str(config.get("serial", "")))
        phone = lab.phone(device.serial)
        info = phone.info()
    except AndroidError as err:
        raise DeviceError(str(err)) from err
    phone.wake()
    if phone.locked():
        raise DeviceError("The phone is locked. Unlock it and keep its screen on while QA Bot tests (Developer options: Stay awake).")
    if phone.has(package) and not (config.get("ours") and config.get("package") == package and config.get("serial") == device.serial):
        raise DeviceError(f"The app {package} is already on this phone, and QA Bot did not install it. QA Bot clears the data of the app "
                          "before every test case, so it does not touch an app that may hold your data. Uninstall it first, or use a test phone.")
    say(f"Installing {apk.name} ({package}) on {describe_device(info)}.")
    try:
        phone.install(apk)
    except AndroidError as err:
        raise DeviceError(f"The app could not be installed: {err}") from err
    config.update(package=package, serial=device.serial, ours=True, device=info)
    save_config(folder, project, config)
    return phone, package, info


def open_app(phone: Phone, package: str, clear: bool, sleep: Callable[[float], None] = time.sleep) -> Screen | None:
    """Open the app fresh: stopped, its data cleared, its crash log empty. The screen once it is in front."""
    phone.stop(package)
    if clear:
        phone.clear(package)
    phone.clear_log()
    phone.launch(package)
    deadline = time.monotonic() + OPEN_S
    while time.monotonic() < deadline:
        if phone.foreground() == package:
            sleep(1.5)  # let it draw
            return phone.look()
        if phone.crashes(package):
            return None
        sleep(0.8)
    return None


def read_app(studio: Studio, project: Project, lab: AndroidLab, folder: Path, shots: Path, say: Callable[[str], None]) -> list[Draft]:
    phone, package, info = ready_phone(lab, folder, project, say)
    screen = open_app(phone, package, clear=True)
    picture = phone.picture()
    crash = phone.crashes(package)
    phone.stop(package)
    studio.clear_pages(project.id)
    if screen is None:
        say("The app did not open." + (f" Android says: {crash[1] if len(crash) > 1 else crash[0]}" if crash else ""))
        studio.save_page(project.id, MAIN, package, {"kind": "android", "package": package, "device": describe_device(info),
                                                     "lines": [], "buttons": [], "fields": [], "windows": [], "log": "\n".join(crash)})
    else:
        data = first_screen(screen, package, info)
        studio.save_page(project.id, MAIN, package, data)
        say(f"The app opened on {data['device']}. QA Bot read {len(data['lines'])} texts, {len(data['buttons'])} buttons "
            f"and {len(data['fields'])} fields.")
    if picture:
        (shots / "apps").mkdir(parents=True, exist_ok=True)
        (shots / "apps" / f"{project.id}.jpg").write_bytes(picture)
    return android_cases(screen, package, project.name)


# --------------------------------------------------------------------------
# Running
# --------------------------------------------------------------------------


class AndroidRunner(Runner):
    FATAL = (DeviceError,)
    FATAL_WORDS = "The Android device could not be used"

    def __init__(self, studio: Studio, shots: Path, *, lab: AndroidLab, folder: Path,
                 should_stop: Callable[[int], bool] = lambda _run: False, live: LiveScreen | None = None,
                 sleep: Callable[[float], None] = time.sleep, live_every_s: float = 1.0) -> None:
        super().__init__(studio, shots, should_stop=should_stop, live=live)
        self.lab = lab
        self.folder = folder
        self._sleep = sleep
        self._live_every_s = live_every_s

    def _open(self, project: Project) -> Any:
        return nullcontext(None)

    @contextmanager
    def _pictures(self, phone: Phone, run_id: int) -> Iterator[None]:
        stop = threading.Event()

        def feed() -> None:
            while not stop.is_set():
                try:
                    picture = phone.picture()
                except Exception:  # noqa: BLE001 - the live view must never break a case
                    picture = b""
                if picture:
                    self.live.frame(run_id, picture)
                stop.wait(self._live_every_s)
        thread = threading.Thread(target=feed, name="live-phone", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=10)

    def _attempt(self, _browse: Any, project: Project, run: Run, case: Case, device: str, result_id: int) -> Outcome:
        studio = self.studio
        studio.clear_steps(result_id)
        config = load_config(self.folder, project)
        package = str(config.get("package", ""))
        if not package or not config.get("ours"):
            raise DeviceError("The app is not installed by QA Bot yet. Read the app again.")
        try:
            chosen = self.lab.pick(str(config.get("serial", "")))
        except AndroidError as err:
            raise DeviceError(str(err)) from err
        phone = self.lab.phone(chosen.serial)
        phone.wake()
        if phone.locked():
            raise DeviceError("The phone is locked. Unlock it and keep its screen on while QA Bot tests.")
        width, height = phone.size()
        self.live.new_case(run.id)
        self.live.address(run.id, describe_device(config.get("device") or {}))
        self.live.doing(run.id, f"Open {project.name} (its data cleared)")
        with self._pictures(phone, run.id):
            try:
                first = open_app(phone, package, clear=True, sleep=self._sleep)
                picture = self._save(run, result_id, 1, phone.picture())
                if first is None:
                    crash = phone.crashes(package)
                    actual = f"The app did not open within {OPEN_S} seconds." + (f" It crashed: {short(_reason(crash), 200)}" if crash else "")
                    studio.add_step(result_id, 1, f"Open {project.name}", "failed", picture)
                    owner = any(check.get("own") for check in case.checks)
                    if not owner:
                        actual = "Blocked: the app does not open, so this case cannot be tried. " + actual
                    return Outcome(False, actual, "app_opens", self._evidence_of(chosen, None, crash, ""), blocked=not owner)
                studio.add_step(result_id, 1, f"Open {project.name}", "done", picture)
                current: Screen | None = first
                typed: list[str] = []
                n = 1
                for n, step in enumerate(case.steps, start=2):
                    text = describe(step)
                    self.live.doing(run.id, text)
                    try:
                        current = self._do(phone, package, step, current, typed, run.id, width, height)
                    except (AndroidError, StepFailed) as problem:
                        studio.add_step(result_id, n, f"{text}: {problem}", "failed", self._save(run, result_id, n, phone.picture()))
                        return Outcome(False, f"{text}: {problem}", "step", self._evidence_of(chosen, current, phone.crashes(package), package))
                    studio.add_step(result_id, n, text, "done", self._save(run, result_id, n, phone.picture()))
                self.live.doing(run.id, f"Check: {case.expected}")
                after = phone.look()
                crash = phone.crashes(package)
                failures: list[tuple[str, str]] = []
                notes: list[str] = []
                for check in case.checks:
                    ok, actual = self._check_android(str(check.get("check")), phone, package, first, after, typed, crash)
                    if not ok:
                        failures.append((str(check.get("check")), actual))
                    elif actual:
                        notes.append(actual)
                picture = self._save(run, result_id, n + 1, phone.picture())
                evidence = self._evidence_of(chosen, after, crash, package)
            finally:
                phone.stop(package)
        if failures:
            studio.add_step(result_id, n + 1, f"Check: {case.expected}", "failed", picture)
            return Outcome(False, " ".join(actual for _check, actual in failures), failures[0][0], evidence)
        studio.add_step(result_id, n + 1, f"Check: {case.expected}", "passed", picture)
        return Outcome(True, " ".join(notes) or "As expected.", evidence=evidence)

    def _do(self, phone: Phone, package: str, step: dict[str, Any], current: Screen | None, typed: list[str], run_id: int,
            width: int, height: int) -> Screen | None:
        action = step.get("do")
        if action == "wait":
            self._sleep(min(float(step.get("s", 1)), 60.0))
            return current
        if action in ("tap_text", "click_text"):
            screen = current or phone.look()
            node = screen.find(str(step.get("text", "")), package)
            if node is None:
                raise StepFailed(f"“{short(str(step.get('text')), 60)}” is not on the screen.")
            self.live.click(run_id, node.center[0], node.center[1], width, height)
            phone.tap(*node.center)
            return None
        if action == "fill":
            screen = current or phone.look()
            node = screen.field(str(step.get("field", "")), package)
            if node is None:
                raise StepFailed(f"The field “{short(str(step.get('field')), 40)}” is not on the screen.")
            self.live.click(run_id, node.center[0], node.center[1], width, height)
            phone.tap(*node.center)
            value = str(step.get("value", ""))
            phone.type(value)
            typed.append(value)
            return None
        if action == "key":
            phone.key(str(step.get("keys", "")))
            return None
        raise StepFailed(f"The step {action!r} is not known.")

    def _check_android(self, name: str, phone: Phone, package: str, first: Screen, after: Screen, typed: list[str],
                       crash: list[str]) -> tuple[bool, str]:
        density = max(1, phone.density())
        if name == "app_opens":
            return True, ""
        if name == "no_crash":
            if crash:
                return False, f"The app crashed: {short(_reason(crash), 220)}"
            dialog = [t for t in after.texts() if CRASH_WORDS.search(t)]
            if dialog:
                return False, f"Android shows: “{short(dialog[0], 120)}”."
            return True, ""
        if name == "still_running":
            if not phone.alive(package) or phone.foreground() != package:
                return False, "The app stopped: it is no longer on the screen." + (f" It crashed: {short(_reason(crash), 200)}" if crash else "")
            return True, ""
        if name == "labels":
            missing = [n for n in first.of(package) if n.clickable and n.enabled and not n.editable and not n.label
                       and not any(o.label and n.x <= o.center[0] <= n.x + n.w and n.y <= o.center[1] <= n.y + n.h for o in first.nodes if o is not n)]
            if missing:
                one = missing[0]
                return False, (f"{len(missing)} button{'s have' if len(missing) > 1 else ' has'} no text and no content description, "
                               f"so TalkBack cannot say what {'they do' if len(missing) > 1 else 'it does'}: for example "
                               f"a {one.cls.rsplit('.', 1)[-1]} at {one.x}, {one.y}" + (f" ({one.rid})" if one.rid else "") + ".")
            return True, ""
        if name == "touch_targets":
            least = 48 * density / 160 - 2
            small = [n for n in first.of(package) if n.clickable and n.enabled and 0 < min(n.w, n.h) < least]
            if small:
                one = small[0]
                size = f"{round(one.w * 160 / density)} × {round(one.h * 160 / density)} dp"
                return False, f"{len(small)} touch target{'s are' if len(small) > 1 else ' is'} smaller than 48 dp: for example " \
                              f"“{one.label or one.cls.rsplit('.', 1)[-1]}” ({size})."
            return True, ""
        if name == "rejected":
            before = {" ".join(t.lower().split()) for t in first.texts(package)}
            new = [t for t in after.texts(package) if " ".join(t.lower().split()) not in before
                   and not any(v and v.lower() in t.lower() for v in typed)]
            message = " ".join(new)
            if crash:
                return False, f"The app crashed when the empty form was sent: {short(_reason(crash), 200)}"
            if _ERROR_WORDS.search(message):
                return True, f"Refused: {short(message, 120)}"
            if message:
                return False, f"The app took the empty form: it showed “{short(message, 120)}” and no error message."
            return True, "Nothing happened: the app did not take the empty form (it showed no message)."
        return False, f"The check {name!r} is not known."

    @staticmethod
    def _evidence_of(device: Device, screen: Screen | None, crash: list[str], package: str) -> dict[str, Any]:
        return {
            "machine": f"Android device {device.model or device.serial} (USB debugging), the data of the app cleared before the case",
            "log": crash[:15],
            "windows": [],
            "screen_text": (screen.texts(package) if screen else [])[:40],
        }


def _reason(crash: list[str]) -> str:
    """The exception of a crash log: the line after "Process: ...", or the first line."""
    for line in crash:
        if re.search(r"(Exception|Error)\b", line) and not line.startswith("Process:"):
            return line.strip()
    return crash[0].strip() if crash else ""
