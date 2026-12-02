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

from qa.lab.android import (CRASH_WORDS, SYSTEM_OVER, Adb, AndroidError, Device, Node, Phone, Screen, apk_package, find_adb,
                            get_platform_tools, same_install, wireless)
from qa.lab.emulator import SERIAL as VIRTUAL
from qa.lab.emulator import Emulator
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


class NotTheApp(StepFailed):
    """A window that is not the app's has the focus: QA Bot does not tap. Not a bug of the app."""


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


def is_virtual(config: dict[str, Any]) -> bool:
    """Does the project test on QA Bot's own virtual phone (not on a phone of yours)? Only the flag of the
    project decides: an emulator of yours can have the same adb name."""
    return bool(config.get("virtual"))


class AndroidLab:
    """The Android devices of this machine, through adb: QA Bot's virtual phone, and phones of yours."""

    def __init__(self, adb: Adb | None = None, *, cache_s: float = 5.0, virtual: Emulator | None = None) -> None:
        self.adb = adb or Adb()
        self.virtual = virtual if virtual is not None else Emulator(lambda: self._adb_now())
        self._cache_s = cache_s
        self._checked: tuple[float, dict[str, Any]] | None = None

    def _adb_now(self) -> Adb:
        """adb, also when it was downloaded after the hub started (with the virtual phone)."""
        if not self.adb.found():
            path = find_adb()
            if path:
                self.adb = Adb(exe=path)
        return self.adb

    def check(self, fresh: bool = False) -> dict[str, Any]:
        if not fresh and self._checked is not None and time.monotonic() - self._checked[0] < self._cache_s:
            return self._checked[1]
        found = self._adb_now().found()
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
        virtual = self.virtual.summary()
        # QA Bot's own phone is shown in its own panel. The emulator on its port is a device of yours only when it
        # said so (or QA Bot's phone is not on this computer): the same rule as pick(), so the form never offers
        # a device that pick() then refuses.
        yours = virtual["state"] in ("other", "missing")
        result = {"adb": self.adb.exe if found else "", "devices": [d for d in listed if yours or d["serial"] != VIRTUAL],
                  "virtual": virtual}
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

    def pick(self, wanted: str = "", *, only: bool = False, hw: str = "", virtual: bool = False, checked: bool = False) -> Device:
        """A connected device: the wanted one if it is there (by its adb name, or by its own serial number
        when it came back under a new Wi-Fi address). With only=True never another one.

        The project decides, not the adb name: virtual=True is QA Bot's own phone and nothing else (an
        emulator of yours on its port is never taken), and a project for a phone of yours never gets
        QA Bot's phone, also when an emulator of yours once had the same adb name. checked=True: the caller
        has just found QA Bot's phone usable (Emulator.usable), so it is not asked a second time."""
        if not self.adb.found():
            raise DeviceError("adb (Android platform-tools) is not installed on this machine.")
        devices = self.adb.devices()
        ready = [d for d in devices if d.state == "device"]
        if virtual:
            there = [d for d in ready if d.serial == VIRTUAL]
            if not there:
                raise DeviceError("QA Bot's virtual phone is not on. Start it in the Test lab, or run the test again.")
            why = "" if checked else self.virtual.usable()  # asked now: the app is installed or cleared next
            if why:
                raise DeviceError(why)
            return there[0]
        if only and not (wanted or hw):
            raise DeviceError("QA Bot does not know the phone of this project. Read the app again.")
        asked: list[bool] = []

        def yours(device: Device) -> bool:
            """QA Bot's own phone (or one that may be) is never a phone of yours. Its console is asked only when that
            emulator could be the one chosen, so a test on a USB phone never waits for a busy virtual phone."""
            if device.serial != VIRTUAL:
                return True
            if not asked:  # a busy console gets a few tries, as for QA Bot's own phone: a run is never lost to one slow answer
                asked.append(self.virtual.identity(fresh=True, patient=True) == "other")
            return asked[0]
        pools = [ready]
        if wanted or hw:
            mine = [d for d in ready if self.same(d.serial, wanted, hw) and yours(d)]
            if len(mine) > 1:  # one phone over two links (USB and Wi-Fi): the saved name first, then the cable
                mine.sort(key=lambda d: (d.serial != wanted, wireless(d.serial)))
            if only and not mine:
                raise DeviceError(f"The phone of this project ({wanted or hw}) is not connected. Connect it again "
                                  "(QA Bot tests only on the phone where it installed the app).")
            pools = [mine, [d for d in ready if d.serial == wanted], ready]
        for pool in pools:
            chosen = next((d for d in pool if yours(d)), None)
            if chosen is not None:
                return chosen
        waiting = [d for d in devices if d.state == "unauthorized"]
        if waiting:
            raise DeviceError("The phone asks to allow USB debugging: unlock it and tap Allow.")
        raise DeviceError("No Android device is connected. Connect the phone with USB debugging on.")

    def phone(self, serial: str) -> Phone:
        return Phone(self.adb, serial)

    def hardware_id(self, serial: str) -> str:
        try:
            return self.phone(serial).hardware_id()
        except AndroidError:
            return ""

    def same(self, serial: str, wanted: str, hw: str, here: str | None = None) -> bool:
        """Is the device `serial` the phone that was `wanted` (its adb name) with the serial number `hw`?

        A USB name is the phone itself (emulators can share a serial number, so the name decides).
        A Wi-Fi name can belong to another phone later (the same address and port), so there the
        serial number decides; it also finds the phone again under a new Wi-Fi name. An older project
        (or a phone that hides its serial number) has only the Wi-Fi name.
        """
        if wanted and serial == wanted and not wireless(wanted):
            return True
        if hw and (wireless(serial) or wireless(wanted)):
            known = self.hardware_id(serial) if here is None else here
            return bool(known) and known == hw
        return bool(wanted) and serial == wanted and not hw


def installed_on(config: dict[str, Any]) -> list[dict[str, str]]:
    """Every phone where QA Bot installed the app of a project: its adb name and its serial number."""
    listed = config.get("installed")
    if isinstance(listed, list):
        return [{"serial": str(e.get("serial", "")), "hw": str(e.get("hw", "")), "since": str(e.get("since", ""))}
                for e in listed if isinstance(e, dict)]
    if config.get("ours") and config.get("serial"):  # a project from before the list
        return [{"serial": str(config["serial"]), "hw": str(config.get("hw", "")), "since": str(config.get("since", ""))}]
    return []


def settle_legacy(lab: AndroidLab, folder: Path, project: Project, config: dict[str, Any]) -> dict[str, Any]:
    """An older QA Bot could install the app of a project for a phone of yours on its own virtual phone (when that
    phone of yours was not connected), and save its adb name. Such a project becomes a virtual project again, but
    only when QA Bot's own phone runs now and holds exactly that install of the app (the same first-install time):
    an emulator of yours with the same adb name never turns a project into a virtual one."""
    if is_virtual(config) or str(config.get("serial", "")) != VIRTUAL or not config.get("ours"):
        return config
    package, since = str(config.get("package", "")), str(config.get("since", ""))
    if not (package and since) or VIRTUAL not in {d.serial for d in lab.adb.devices() if d.state == "device"}:
        return config
    if lab.virtual.usable():
        return config  # not surely QA Bot's own phone (or not on): nothing is decided
    try:
        phone = lab.phone(VIRTUAL)
        if not (phone.has(package) and same_install(phone.first_install(package), since)):
            return config
    except AndroidError:
        return config
    settled = {**config, "virtual": True}
    save_config(folder, project, settled)
    return settled


def uninstall_ours(lab: AndroidLab, config: dict[str, Any]) -> list[str]:
    """Remove the app from every phone where QA Bot installed it, and from no other. What was done, in words."""
    package = str(config.get("package", ""))
    said: list[str] = []
    for entry in installed_on(config) if package else []:
        try:
            on_virtual, checked = entry["serial"] == VIRTUAL and is_virtual(config), False
            if entry["serial"] == VIRTUAL and not on_virtual and lab.adb.found() \
                    and VIRTUAL in {d.serial for d in lab.adb.devices() if d.state == "device"}:
                # A copy an older QA Bot put on its own phone instead of a phone of yours is removed there only while that
                # phone surely is QA Bot's own; on an emulator of yours as on any phone of yours; else it stays. Asked
                # once (and only when an emulator is there), so a console that does not answer is waited for only once.
                who = lab.virtual.identity(fresh=True, patient=True)
                if who != "other":
                    why = lab.virtual.why_not(who)
                    if why:
                        raise DeviceError(why)  # neither QA Bot's own phone nor surely an emulator of yours
                    on_virtual = checked = True
            device = lab.pick(entry["serial"], only=True, hw=entry["hw"], virtual=on_virtual, checked=checked)
            phone = lab.phone(device.serial)
            if not (entry["since"] and same_install(phone.first_install(package), entry["since"])):
                said.append(f"The app {package} stays on the phone {device.serial}: QA Bot cannot be sure it is the copy it installed "
                            "(it may have been installed again since). Remove it by hand if it is yours to remove.")
                continue
            phone.uninstall(package)
        except DeviceError as err:
            said.append(f"The app {package} stays on the phone {entry['serial']}: {err} Remove it by hand later (Settings → Apps).")
        except AndroidError as err:
            said.append(f"The app {package} could not be removed from the phone {entry['serial']}: {err}")
        else:
            said.append(f"The app {package} was removed from the phone {device.serial}.")
    return said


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
    virtual = is_virtual(config)
    try:
        package = apk_package(apk)
        if virtual:
            lab.virtual.ensure(say)
            device = lab.pick(VIRTUAL, only=True, virtual=True)  # never a phone or an emulator of yours instead
        else:
            # Another phone is fine here: the app is installed on it only if it is not there yet (below).
            device = lab.pick(str(config.get("serial", "")), hw=str(config.get("hw", "")))
        phone = lab.phone(device.serial)
        info = phone.info()
        here = phone.hardware_id()
    except AndroidError as err:
        raise DeviceError(str(err)) from err
    installed = installed_on(config) if config.get("package") == package else []
    there = phone.has(package)
    since = phone.first_install(package) if there else ""
    # QA Bot's own install on this phone, not removed and installed again by someone since then.
    this_phone = [e for e in installed if lab.same(device.serial, e["serial"], e["hw"], here)]
    ours = [e for e in this_phone if e["since"] and same_install(e["since"], since)]
    phone.wake()
    if phone.locked():
        raise DeviceError("The phone is locked. Unlock it and keep its screen on while QA Bot tests (Developer options: Stay awake).")
    if there and not ours and virtual:
        # QA Bot's own phone holds nothing of yours: an older copy (of another project) goes.
        try:
            phone.uninstall(package)
        except AndroidError as err:
            raise DeviceError(f"An older copy of {package} on the virtual phone cannot be removed: {err}") from err
        say(f"An older copy of {package} on QA Bot's virtual phone was removed.")
        there = False  # its old record goes below, with the new one in its place
    if there and not ours:
        raise DeviceError(f"The app {package} is already on this phone, and QA Bot did not install it. QA Bot clears the data of the app "
                          "before every test case, so it does not touch an app that may hold your data. Uninstall it first, or use a test phone.")
    say(f"Installing {apk.name} ({package}) on {describe_device(info)}.")
    try:
        before = phone.packages()
        phone.install(apk)
    except AndroidError as err:
        raise DeviceError(f"The app could not be installed: {err}") from err
    # Recorded at once: the package was not on the phone (or QA Bot had put it there), so it is QA Bot's now.
    hw = here or next((e["hw"] for e in ours if e["hw"]), "")  # a serial number that cannot be read now is not forgotten
    since = phone.first_install(package)
    entry = {"serial": device.serial, "hw": hw, "since": since}
    installed = [e for e in installed if e not in this_phone] + [entry]  # one record for each phone
    config.update(package=package, serial=device.serial, hw=hw, since=since, ours=True, installed=installed[-20:], device=info)
    save_config(folder, project, config)
    try:
        after = phone.packages()
    except AndroidError:
        try:
            after = {package} if phone.has(package) else set()
        except AndroidError as err:
            raise DeviceError(f"The app was installed, but the phone does not say under which name ({err}). Read the app again.") from err
    if package not in after:
        # Android installed the .apk under another name than its manifest says: QA Bot touches neither name.
        config.update(ours=False, installed=[e for e in installed if e != entry])
        save_config(folder, project, config)
        new = sorted(after - before)
        raise DeviceError(f"Android did not install this .apk as {package}, the name in its manifest"
                          + (f" (new on the phone now: {short(', '.join(new), 120)})" if new else "")
                          + ". So QA Bot does not test it, and it removed nothing: remove that app by hand if it came from this .apk.")
    phone.limit(package)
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
        if phone.in_front(package):
            sleep(1.5)  # let it draw
            return phone.look()
        if phone.crashes(package):
            return None
        sleep(0.8)
    return None


def read_app(studio: Studio, project: Project, lab: AndroidLab, folder: Path, shots: Path, say: Callable[[str], None]) -> list[Draft]:
    phone, package, info = ready_phone(lab, folder, project, say)
    try:
        screen = open_app(phone, package, clear=True)
        picture = phone.picture()
        crash = phone.crashes(package)
    finally:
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
        if not screen.of(package):
            say("A screen of Android was over the app (for example a permission question), so its buttons could not be read. "
                "The cases about its screen are blocked while that screen comes first.")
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
        self._settled: set[tuple[int, int]] = set()  # (run, project) whose older set-up was looked at (settle_legacy)

    def _open(self, project: Project) -> Any:
        return nullcontext(None)

    def _legacy_hint(self) -> str:
        """How to go on with an older project, set up on the adb name of QA Bot's phone, whose phone cannot be used now."""
        virtual = self.lab.virtual
        if not virtual.why_not(virtual.identity()):
            # QA Bot's phone is on, so settle_legacy looked at it: it does not hold the copy QA Bot installed for this project.
            return (f"This project was set up on {VIRTUAL}. QA Bot's virtual phone is on, but the app on it is not the copy QA Bot "
                    "installed for this project (it was removed or installed again since). Read the app again.")
        return (f"This project was set up on {VIRTUAL}. If that was QA Bot's virtual phone, start it in the Test lab and run again "
                "(QA Bot then finds its copy of the app there); if it is an emulator of yours, start that one.")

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
        serial = str(config.get("serial", ""))
        if not package or not serial or not config.get("ours"):
            raise DeviceError("The app is not installed by QA Bot yet. Read the app again.")
        try:
            if (run.id, project.id) not in self._settled:  # once a run: it may ask a busy phone for a minute
                config = settle_legacy(self.lab, self.folder, project, config)
                self._settled.add((run.id, project.id))
            if is_virtual(config):
                self.lab.virtual.ensure(lambda text: self.live.doing(run.id, text))
            # Only the phone where QA Bot installed the app: the data of the app is cleared before every case.
            chosen = self.lab.pick(serial, only=True, hw=str(config.get("hw", "")), virtual=is_virtual(config))
        except (AndroidError, DeviceError) as err:  # pick() says DeviceError, adb and the emulator AndroidError
            if serial == VIRTUAL and not is_virtual(config):
                raise DeviceError(f"{err} {self._legacy_hint()}") from err
            if isinstance(err, DeviceError):
                raise
            raise DeviceError(str(err)) from err
        phone = self.lab.phone(chosen.serial)
        since = str(config.get("since", ""))
        if not (since and same_install(phone.first_install(package), since)):
            raise DeviceError(f"The app {package} on the phone is not surely the copy QA Bot installed (it was removed or installed "
                              "again since), so QA Bot does not clear it. Read the app again.")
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
                    return Outcome(False, actual, "app_opens", self._evidence_of(chosen, config, None, crash, ""), blocked=not owner)
                studio.add_step(result_id, 1, f"Open {project.name}", "done", picture)
                if not first.of(package) and _needs_screen(case):
                    over = next((t for t in first.texts() if t.strip()), "a screen of Android")
                    return Outcome(False, f"Blocked: a screen of Android is over the app (“{short(over, 80)}”), for example a permission "
                                          "question, so the screen of the app cannot be tried.", "app_opens",
                                   self._evidence_of(chosen, config, first, [], package), blocked=True)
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
                        # The phone or another window, not the app: the case is blocked, no bug is written.
                        blocked = isinstance(problem, (AndroidError, NotTheApp))
                        return Outcome(False, ("Blocked: " if blocked else "") + f"{text}: {problem}", "step",
                                       self._evidence_of(chosen, config, current, phone.crashes(package), package), blocked=blocked)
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
                evidence = self._evidence_of(chosen, config, after, crash, package)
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
            node = phone.look().find(str(step.get("text", "")), package)  # the screen now, never an older one
            if node is None:
                raise StepFailed(f"“{short(str(step.get('text')), 60)}” is not on the screen.")
            self._own_window(phone, package)
            self.live.click(run_id, node.center[0], node.center[1], width, height)
            phone.tap(*node.center)
            return None
        if action == "fill":
            node = phone.look().field(str(step.get("field", "")), package)
            if node is None:
                raise StepFailed(f"The field “{short(str(step.get('field')), 40)}” is not on the screen.")
            self._own_window(phone, package)
            self.live.click(run_id, node.center[0], node.center[1], width, height)
            phone.tap(*node.center)
            value = str(step.get("value", ""))
            self._own_window(phone, package)
            phone.type(value)
            typed.append(value)
            return None
        if action == "key":
            self._own_window(phone, package)
            phone.key(str(step.get("keys", "")))
            return None
        raise StepFailed(f"The step {action!r} is not known.")

    @staticmethod
    def _own_window(phone: Phone, package: str) -> None:
        """Just before a tap: the window that gets it is the app's. A dialog of Android (remove an app,
        allow something) that came over it is never tapped: QA Bot touches only the app under test."""
        focused = phone.focused()
        if focused != package:
            raise NotTheApp(f"Another window ({focused or 'of Android'}) has the focus, not the app, so QA Bot did not tap: "
                            "it touches only the app under test.")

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
            if crash:
                return False, f"The app stopped: it crashed: {short(_reason(crash), 200)}"
            if not phone.alive(package):
                return False, "The app stopped: its process is gone."
            front = phone.foreground()
            if front == package or front in SYSTEM_OVER:
                return True, ""
            homes = phone.home_apps()
            if front and front not in homes and phone.has_activity(package):
                return True, f"The app opened another app ({front}) and still runs."
            if front and front in homes:
                return False, "The app closed: the home screen of the phone is shown."
            return False, "The app closed itself" + (f": {front} is on the screen now." if front else ".")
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
    def _evidence_of(device: Device, config: dict[str, Any], screen: Screen | None, crash: list[str], package: str) -> dict[str, Any]:
        info = config.get("device") or {}
        name = describe_device(info) if info.get("model") else (device.model or device.serial)
        link = "Wi-Fi debugging" if wireless(device.serial) else "USB debugging"
        where = f"QA Bot's virtual phone, {name} (the Android Emulator)" if is_virtual(config) else f"Android device {name} ({link})"
        return {
            "machine": f"{where}; the data of the app was cleared before the case",
            "log": crash[:15],
            "windows": [],
            "screen_text": (screen.texts(package) if screen else [])[:40],
        }


def _needs_screen(case: Case) -> bool:
    """Does the case use the screen of the app (its buttons, fields or texts)?"""
    return any(step.get("do") in ("tap_text", "click_text", "fill") for step in case.steps) or \
        any(check.get("check") in ("labels", "touch_targets", "rejected") for check in case.checks)


def _reason(crash: list[str]) -> str:
    """The exception of a crash log: the line after "Process: ...", or the first line."""
    for line in crash:
        if re.search(r"(Exception|Error)\b", line) and not line.startswith("Process:"):
            return line.strip()
    return crash[0].strip() if crash else ""
