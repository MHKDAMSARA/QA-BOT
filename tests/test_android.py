"""The Android QA engineer: adb, the UI tree, the plan, the runner, and its safety rules.

Most tests use a fake phone with the faults of tests/android_app (a crash on Help, a form
that takes empty fields, a star button without a label). The last test uses a real phone:
it runs only with QA_ANDROID=1, because it installs the test app on the connected phone.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any

import pytest

from qa.lab.android import Adb, AndroidError, Device, Node, Phone, Screen, apk_package, find_adb, parse_screen
from qa.studio import android
from qa.studio.android import AndroidLab, AndroidRunner, DeviceError, android_cases, buttons, fields
from qa.studio.db import Studio
from qa.studio.worker import Worker

HERE = Path(__file__).parent
APK = HERE / "android_app" / "contactbook.apk"
PACKAGE = "dev.qabot.contactbook"

UI = b"""<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation="0">
<node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="dev.qabot.contactbook" clickable="false" enabled="true" bounds="[0,0][1080,2400]">
<node index="0" text="Contact book" resource-id="" class="android.widget.TextView" package="dev.qabot.contactbook" clickable="false" enabled="true" bounds="[60,180][700,270]" />
<node index="1" text="" hint="Name" resource-id="" class="android.widget.EditText" package="dev.qabot.contactbook" clickable="true" enabled="true" bounds="[60,280][1020,420]" />
<node index="2" text="Email" resource-id="" class="android.widget.EditText" package="dev.qabot.contactbook" clickable="true" enabled="true" bounds="[60,430][1020,570]" />
<node index="3" text="" resource-id="" class="android.widget.TextView" package="dev.qabot.contactbook" clickable="false" enabled="true" bounds="[60,580][1020,640]" />
<node index="4" text="Save" resource-id="" class="android.widget.Button" package="dev.qabot.contactbook" clickable="true" enabled="true" bounds="[60,660][330,800]" />
<node index="5" text="Clear" resource-id="" class="android.widget.Button" package="dev.qabot.contactbook" clickable="true" enabled="true" bounds="[340,660][610,800]" />
<node index="6" text="Help" resource-id="" class="android.widget.Button" package="dev.qabot.contactbook" clickable="true" enabled="true" bounds="[620,660][890,800]" />
<node index="7" text="" content-desc="" resource-id="" class="android.widget.ImageButton" package="dev.qabot.contactbook" clickable="true" enabled="true" bounds="[900,660][1040,800]" />
</node></hierarchy>"""


# ---- reading an app and a screen ----------------------------------------------


@pytest.mark.skipif(not APK.is_file(), reason="the test app is built by tests/android_app/build.sh in Docker")
def test_the_package_name_is_read_from_the_apk(tmp_path: Path) -> None:
    assert apk_package(APK) == PACKAGE
    fake = tmp_path / "fake.apk"
    fake.write_bytes(b"not a zip")
    with pytest.raises(AndroidError, match="not an Android app"):
        apk_package(fake)


def test_the_screen_is_the_ui_tree_of_android() -> None:
    screen = parse_screen(UI, 1080, 2400)
    assert [n.label for n in screen.of(PACKAGE) if n.label] == ["Contact book", "Name", "Email", "Save", "Clear", "Help"]
    assert screen.find("save") is not None and screen.find("save").center == (195, 730)  # type: ignore[union-attr]
    assert screen.field("name") is not None and screen.field("email").label == "Email"  # type: ignore[union-attr]
    assert buttons(screen, PACKAGE) == ["Save", "Clear", "Help"]  # the fields and the star without a label are not buttons to tap
    assert fields(screen, PACKAGE) == ["Name", "Email"]
    with pytest.raises(AndroidError):
        parse_screen(b"<not xml")


def test_the_plan_of_an_android_app() -> None:
    titles = [d.title for d in android_cases(parse_screen(UI, 1080, 2400), PACKAGE, "Contact book")]
    assert titles == [
        "Contact book installs and opens", "Contact book keeps running for 15 seconds", "Buttons of Contact book have a label for TalkBack",
        "Touch targets of Contact book are at least 48 dp", "Tap “Save”: Contact book keeps running", "Tap “Clear”: Contact book keeps running",
        "Tap “Help”: Contact book keeps running", "“Save” with every field empty is refused", "The Back button works in Contact book",
    ]


def test_dangerous_buttons_are_never_tapped() -> None:
    xml = UI.replace(b'text="Clear"', b'text="Delete account"').replace(b'text="Help"', b'text="Pay now"')
    assert buttons(parse_screen(xml, 1080, 2400), PACKAGE) == ["Save"]


# ---- adb ---------------------------------------------------------------------------


class FakeAdb:
    def __init__(self, answers: dict[str, bytes] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.answers = answers or {}

    def __call__(self, args: list[str], data: bytes | None, timeout: float) -> tuple[int, bytes, bytes]:
        self.calls.append(args[1:])
        line = " ".join(args[1:])
        for key, answer in self.answers.items():
            if key in line:
                return 0, answer, b""
        return 0, b"", b""


def test_devices_and_typing_through_adb() -> None:
    fake = FakeAdb({"devices -l": b"List of devices attached\nR5CT123 device usb:1-1 product:x model:Nord_5 device:y\nZY22 unauthorized usb:1-2\n"})
    adb = Adb(fake, exe="adb")
    assert adb.devices() == [Device("R5CT123", "device", "Nord 5"), Device("ZY22", "unauthorized", "")]
    phone = Phone(adb, "R5CT123", sleep=lambda _s: None)
    phone.type("Test User; rm -rf / && echo $HOME\n")
    sent = fake.calls[-1]
    assert sent[:5] == ["-s", "R5CT123", "shell", "input", "text"]
    assert sent[5] == "Test%sUser\\;%srm%s-rf%s/%s\\&\\&%secho%s\\$HOME"  # the shell of the phone sees only text
    with pytest.raises(AndroidError):
        phone.key("KEYCODE_BACK; reboot")


# ---- a fake phone with the faults of tests/android_app ---------------------------------


class FakePhone:
    started = 0

    def __init__(self, *, has_app: bool = False, locked: bool = False) -> None:
        self.saved = self.crashed = False
        self.front = ""
        self.installed = has_app
        self.is_locked = locked
        self.cleared = 0
        FakePhone.started += 1

    def info(self) -> dict[str, str]:
        return {"maker": "OnePlus", "model": "Nord 5", "release": "14", "sdk": "34", "width": "1080", "height": "2400", "density": "420"}

    def size(self) -> tuple[int, int]:
        return 1080, 2400

    def density(self) -> int:
        return 420

    def locked(self) -> bool:
        return self.is_locked

    def wake(self) -> None:
        pass

    def has(self, package: str) -> bool:
        return self.installed

    def install(self, apk: Path) -> None:
        self.installed = True

    def packages(self) -> set[str]:
        return {"com.android.launcher", "com.whatsapp"} | ({PACKAGE} if self.installed else set())

    def clear(self, package: str) -> None:
        self.cleared += 1
        self.saved = self.crashed = False

    def stop(self, package: str) -> None:
        self.front = ""

    def launch(self, package: str) -> None:
        self.front = PACKAGE
        self.crashed = False

    def foreground(self) -> str:
        return self.front

    def alive(self, package: str) -> bool:
        return self.front == PACKAGE

    def in_front(self, package: str) -> bool:
        return self.front == package

    def has_activity(self, package: str) -> bool:
        return self.front == package

    def focused(self) -> str:
        return self.front

    def first_install(self, package: str) -> str:
        return "2026-11-27 10:00:00" if self.installed else ""

    def limit(self, package: str) -> None:
        pass

    def home_apps(self) -> set[str]:
        return {"com.android.launcher"}

    def hardware_id(self) -> str:
        return "R5CT123HW"

    def clear_log(self) -> None:
        self.crashed = False

    def crashes(self, package: str) -> list[str]:
        if not self.crashed:
            return []
        return ["Process: dev.qabot.contactbook, PID: 4242", "java.lang.IllegalStateException: The help text is missing",
                "at dev.qabot.contactbook.MainActivity.lambda$onCreate$2(MainActivity.java:60)"]

    def look(self) -> Screen:
        if self.crashed:
            return Screen(1080, 2400, [Node("Contact book keeps stopping", "", "", "android.widget.TextView", "android", False, True, False,
                                            100, 1000, 880, 80)])
        xml = UI.replace(b'text="" resource-id="" class="android.widget.TextView" package="dev.qabot.contactbook" clickable="false" enabled="true" bounds="[60,580]',
                         b'text="Saved." resource-id="" class="android.widget.TextView" package="dev.qabot.contactbook" clickable="false" enabled="true" bounds="[60,580]',
                         ) if self.saved else UI
        return parse_screen(xml, 1080, 2400)

    def picture(self) -> bytes:
        return b"\x89PNG a picture"

    def tap(self, x: int, y: int) -> None:
        if 660 <= y <= 800:
            if 60 <= x <= 330:
                self.saved = True
            elif 340 <= x <= 610:
                self.saved = False
            elif 620 <= x <= 890:
                self.crashed = True
                self.front = "com.android.launcher"

    def type(self, text: str) -> None:
        pass

    def key(self, name: str) -> None:
        if name == "KEYCODE_BACK":
            self.front = "com.android.launcher"


class FakeLab(AndroidLab):
    def __init__(self, phone_factory: Any) -> None:
        super().__init__(Adb(FakeAdb(), exe="adb"))
        self._phone = phone_factory

    def pick(self, wanted: str = "", *, only: bool = False, hw: str = "", virtual: bool = False, checked: bool = False) -> Device:
        return Device("R5CT123", "device", "Nord 5")

    def phone(self, serial: str) -> Phone:
        return self._phone()  # type: ignore[no-any-return]


def android_project(tmp_path: Path, phone: FakePhone | None = None) -> tuple[Studio, int, FakeLab, Worker]:
    studio = Studio(tmp_path / "studio.sqlite")
    worker = Worker(studio, tmp_path)
    shared = phone or FakePhone()
    worker.android = FakeLab(lambda: shared)
    project = studio.add_project(name="Contact book", url="app:contactbook.apk", description="", devices=["phone"], may_change=True, kind="android")
    target = tmp_path / "apps" / str(project.id) / "contactbook.apk"
    target.parent.mkdir(parents=True)
    shutil.copyfile(APK, target)
    worker._prepare(project.id)
    return studio, project.id, worker.android, worker  # type: ignore[return-value]


@pytest.mark.skipif(not APK.is_file(), reason="the test app is built by tests/android_app/build.sh in Docker")
def test_a_run_finds_exactly_the_three_faults(tmp_path: Path) -> None:
    studio, project_id, lab, _worker = android_project(tmp_path)
    assert studio.project(project_id).state == "ready", [e.text for e in studio.events(project_id=project_id)]
    assert len(studio.cases(project_id)) == 9
    assert studio.pages(project_id)[0][2]["device"] == "Oneplus Nord 5, Android 14 (API 34)"
    run = studio.add_run(project_id, ["phone"])
    AndroidRunner(studio, tmp_path / "shots", lab=lab, folder=tmp_path, sleep=lambda _s: None, live_every_s=0.05).run(run.id)
    assert studio.run(run.id).state == "done"
    bugs = {b.title: b for b in studio.bugs(project_id)}
    assert set(bugs) == {"Tap “Help”: Contact book stops (crash)", "“Save” with every field empty is accepted", "Buttons without a label for TalkBack"}, \
        [(r.state, r.actual) for r in studio.results(run.id)]
    crash = bugs["Tap “Help”: Contact book stops (crash)"]
    assert crash.severity == "high" and "IllegalStateException" in crash.actual
    assert "ImageButton" in bugs["Buttons without a label for TalkBack"].actual
    assert studio.counts(run.id)["passed"] == 6


@pytest.mark.skipif(not APK.is_file(), reason="the test app is built by tests/android_app/build.sh in Docker")
def test_an_app_that_was_on_the_phone_before_is_never_cleared(tmp_path: Path) -> None:
    phone = FakePhone(has_app=True)
    studio, project_id, _lab, _worker = android_project(tmp_path, phone)
    project = studio.project(project_id)
    assert project.state == "failed" and "already on this phone" in project.note and phone.cleared == 0


@pytest.mark.skipif(not APK.is_file(), reason="the test app is built by tests/android_app/build.sh in Docker")
def test_a_locked_phone_says_what_to_do(tmp_path: Path) -> None:
    studio, project_id, _lab, _worker = android_project(tmp_path, FakePhone(locked=True))
    assert "Unlock it" in studio.project(project_id).note


def test_without_adb_the_lab_says_so() -> None:
    lab = AndroidLab(Adb(exe="Z:/no/such/adb.exe"))
    check = lab.check(fresh=True)
    assert check["adb"] == "" and check["devices"] == [] and check["virtual"]["installed"] is False
    with pytest.raises(DeviceError, match="not installed"):
        lab.pick()


# ---- the real thing: a phone with USB debugging -----------------------------------


@pytest.mark.skipif(os.environ.get("QA_ANDROID") != "1" or not find_adb() or not APK.is_file(),
                    reason="needs QA_ANDROID=1, adb and a phone with USB debugging (it installs the test app on the phone)")
def test_the_real_phone_finds_the_three_faults(tmp_path: Path) -> None:
    studio = Studio(tmp_path / "studio.sqlite")
    worker = Worker(studio, tmp_path)
    project = studio.add_project(name="Contact book", url="app:contactbook.apk", description="", devices=["phone"], may_change=True, kind="android")
    target = tmp_path / "apps" / str(project.id) / "contactbook.apk"
    target.parent.mkdir(parents=True)
    shutil.copyfile(APK, target)
    started = time.monotonic()
    worker._prepare(project.id)
    assert studio.project(project.id).state == "ready", [e.text for e in studio.events(project_id=project.id)]
    run = studio.add_run(project.id, ["phone"])
    AndroidRunner(studio, tmp_path / "shots", lab=worker.android, folder=tmp_path).run(run.id)
    titles = sorted(b.title for b in studio.bugs(project.id))
    print(f"the real phone run took {time.monotonic() - started:.0f} s:", [(r.state, r.actual[:80]) for r in studio.results(run.id)])
    assert {"Tap “Help”: Contact book stops (crash)", "“Save” with every field empty is accepted", "Buttons without a label for TalkBack"} <= set(titles)
    android.Phone(worker.android.adb, android.load_config(tmp_path, project)["serial"]).uninstall(PACKAGE)


# ---- setting up from the Test lab page -------------------------------------------


def test_the_platform_tools_are_unpacked_into_the_folder_of_the_hub_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import zipfile

    from qa.lab import android as lab_android

    monkeypatch.setenv("QA_HOME", str(tmp_path / "home"))
    adb_name = "adb.exe" if os.name == "nt" else "adb"

    def fetch(url: str, target: Path) -> None:
        assert url.startswith("https://dl.google.com/android/repository/platform-tools-latest-")
        with zipfile.ZipFile(target, "w") as tools:
            tools.writestr(f"platform-tools/{adb_name}", b"the adb program")
            tools.writestr("platform-tools/../../evil.txt", b"outside")
            tools.writestr("other/thing.txt", b"not of the tools")

    path = lab_android.get_platform_tools(fetch)
    assert Path(path) == tmp_path / "home" / "platform-tools" / adb_name and Path(path).read_bytes() == b"the adb program"
    assert not (tmp_path / "evil.txt").exists() and not (tmp_path / "home" / "evil.txt").exists()
    assert not list((tmp_path / "home").glob("platform-tools*.zip"))  # the download is removed
    assert lab_android.find_adb() == path or shutil.which("adb")  # the hub uses its own copy


def test_pairing_from_the_page_takes_only_a_phone_of_your_network(tmp_path: Path) -> None:
    from qa.studio.web import StudioWeb

    studio = Studio(tmp_path / "studio.sqlite")
    worker = Worker(studio, tmp_path)
    fake = FakeAdb({"pair": b"Successfully paired to 192.168.1.23:37155 [guid=adb-x]", "connect": b"connected to 192.168.1.23:41239"})
    worker.android = AndroidLab(Adb(fake, exe="adb"))
    web = StudioWeb(studio, worker, tmp_path, machine=lambda: {"browser": "", "memory": None, "disk_free_gb": None, "cpus": 1, "models": None,
                                                                 "adb": "", "docker": ""})
    for form in ({"address": "8.8.8.8:5555", "code": "123456"}, {"address": "192.168.1.23:37155", "code": "12a456"},
                 {"address": "192.168.1.23:37155; reboot", "code": "123456"}):
        answer = web.post("/lab/android/pair", form, "c")
        assert answer is not None and "problem=" in answer.headers["Location"], form
    assert not any(call[0] == "pair" for call in fake.calls)  # nothing reached adb
    answer = web.post("/lab/android/pair", {"address": "192.168.1.23:37155", "code": "123456"}, "c")
    assert answer is not None and "done=" in answer.headers["Location"] and ["pair", "192.168.1.23:37155", "123456"] in fake.calls
    answer = web.post("/lab/android/connect", {"address": "192.168.1.23:41239"}, "c")
    assert answer is not None and "done=" in answer.headers["Location"]
    page = web.get("/machines", {}, "c")
    assert page is not None and b'id="android"' in page.body and b"Pairing code" in page.body


# ---- the review: never another phone, never an old screen, only this app's crashes ----


@pytest.mark.skipif(not APK.is_file(), reason="the test app is built by tests/android_app/build.sh in Docker")
def test_a_run_never_uses_another_phone(tmp_path: Path) -> None:
    studio, project_id, _lab, _worker = android_project(tmp_path)
    assert android.load_config(tmp_path, studio.project(project_id))["serial"] == "R5CT123"
    other = FakeAdb({"devices -l": b"List of devices attached\nZZ99 device usb:1-1 product:x model:Pixel_8 device:y\n"})
    run = studio.add_run(project_id, ["phone"])
    AndroidRunner(studio, tmp_path / "shots", lab=AndroidLab(Adb(other, exe="adb")), folder=tmp_path, sleep=lambda _s: None).run(run.id)
    assert studio.run(run.id).state == "failed" and "R5CT123" in studio.run(run.id).note
    assert not any(word in call for call in other.calls for word in ("pm", "am", "install", "input"))  # nothing done on the other phone
    with pytest.raises(DeviceError, match="not connected"):
        AndroidLab(Adb(other, exe="adb")).pick("R5CT123", only=True)
    assert AndroidLab(Adb(other, exe="adb")).pick("R5CT123").serial == "ZZ99"  # reading an app may use another phone
    # The same phone back under a new Wi-Fi address (Wireless debugging gives a new port after a reconnect):
    again = FakeAdb({"devices -l": b"List of devices attached\n192.168.1.23:40001 device product:x model:Nord_5 device:y\n",
                     "getprop ro.serialno": b"R5CT123HW"})
    assert AndroidLab(Adb(again, exe="adb")).pick("R5CT123", only=True, hw="R5CT123HW").serial == "192.168.1.23:40001"


def test_a_failed_screen_dump_is_an_error_not_an_old_screen() -> None:
    fake = FakeAdb({"uiautomator dump": b"ERROR: null root node returned by UiTestAutomationBridge.", "exec-out cat": UI})
    waits: list[float] = []
    with pytest.raises(AndroidError, match="cannot be read now"):
        Phone(Adb(fake, exe="adb"), "R5CT123", sleep=waits.append).look()
    assert ["-s", "R5CT123", "shell", "rm", "-f", "/data/local/tmp/qa-bot-ui.xml"] in fake.calls  # an old dump is removed first
    assert sum("dump" in call for call in fake.calls) == 3 and waits == [1.0, 1.0]  # three tries, then the case is blocked
    assert not any("cat" in call for call in fake.calls)  # a failed dump is never read
    fake = FakeAdb({"uiautomator dump": b"UI hierchary dumped to: /data/local/tmp/qa-bot-ui.xml", "exec-out cat": UI,
                    "wm size": b"Physical size: 1080x2400"})
    assert Phone(Adb(fake, exe="adb"), "R5CT123").look().find("Save", PACKAGE) is not None


def test_a_screen_dump_that_fails_once_is_tried_again() -> None:
    # Seen on the real virtual phone: right after an app crashed, one dump failed and the case was blocked.
    answers = [b"ERROR: could not get idle state.", b"UI hierchary dumped to: /data/local/tmp/qa-bot-ui.xml"]

    class Flaky(FakeAdb):
        def __call__(self, args: list[str], data: bytes | None, timeout: float) -> tuple[int, bytes, bytes]:
            if "dump" in args:
                self.calls.append(args[1:])
                return 0, answers.pop(0), b""
            return super().__call__(args, data, timeout)

    fake = Flaky({"exec-out cat": UI, "wm size": b"Physical size: 1080x2400"})
    screen = Phone(Adb(fake, exe="adb"), "R5CT123", sleep=lambda _s: None).look()
    assert screen.find("Save", PACKAGE) is not None and answers == []
    rm = ["-s", "R5CT123", "shell", "rm", "-f", "/data/local/tmp/qa-bot-ui.xml"]
    assert fake.calls.count(rm) == 3  # before each try (no half dump of the first is read) and after the read


def test_only_crashes_of_this_package_count() -> None:
    log = (b"--------- beginning of crash\nFATAL EXCEPTION: main\nProcess: dev.qabot.contactbook.helper, PID: 77\n"
           b"java.lang.RuntimeException: not ours\n")
    fake = FakeAdb({"date": b"11-27_10:14:03", "logcat -d": log})
    phone = Phone(Adb(fake, exe="adb"), "R5CT123")
    phone.clear_log()
    assert phone.crashes(PACKAGE) == []
    assert ["-s", "R5CT123", "shell", "date", "+%m-%d_%H:%M:%S"] in fake.calls  # no space: adb shell splits at spaces
    assert ["-s", "R5CT123", "logcat", "-d", "-b", "crash", "-T", "11-27 10:14:03.000"] in fake.calls  # only since the case started
    fake.answers["logcat -d"] = log.replace(b".helper, PID: 77", b", PID: 78")
    assert "Process: dev.qabot.contactbook, PID: 78" in phone.crashes(PACKAGE)


def test_a_permission_question_over_the_app_is_still_the_app() -> None:
    fake = FakeAdb({"dumpsys activity": b"  topResumedActivity=ActivityRecord{1 u0 com.google.android.permissioncontroller/.GrantPermissionsActivity t9}",
                    "pidof": b"4242"})
    assert Phone(Adb(fake, exe="adb"), "R5CT123").in_front(PACKAGE)
    fake.answers["pidof"] = b""
    assert not Phone(Adb(fake, exe="adb"), "R5CT123").in_front(PACKAGE)


def test_wifi_names_of_adb_count_as_wifi() -> None:
    from qa.lab.android import wireless

    assert wireless("192.168.1.23:41239") and wireless("adb-R5CT123-AbCd12._adb-tls-connect._tcp")
    assert not wireless("R5CT123") and not wireless("emulator-5554")


def test_a_late_picture_of_an_ended_run_is_thrown_away() -> None:
    from qa.studio.live import LiveScreen

    live = LiveScreen()
    live.frame(7, b"\x89PNG one")
    live.end(7)
    live.frame(7, b"\x89PNG late")
    assert live.get(7) is None
    live.begin(7)  # a new run with the same id
    live.frame(7, b"\x89PNG new")
    got = live.get(7)
    assert got is not None and got.jpeg == b"\x89PNG new"


def test_crash_bugs_have_clear_titles() -> None:
    from qa.studio.run import _crash_title

    assert _crash_title("Contact book installs and opens") == "The app crashes when it opens"
    assert _crash_title("Contact book keeps running for 15 seconds") == "Contact book crashes within 15 seconds"
    assert _crash_title("Tap “Help”: Contact book keeps running") == "Tap “Help”: Contact book crashes"
    assert _crash_title("The Back button works in Contact book") == "Contact book crashes on the Back button"


def test_every_problem_of_the_phone_setup_goes_back_to_the_page(tmp_path: Path) -> None:
    from qa.studio.web import StudioWeb

    class Broken(AndroidLab):
        def get_tools(self) -> str:
            raise PermissionError("adb.exe is in use")

    studio = Studio(tmp_path / "studio.sqlite")
    worker = Worker(studio, tmp_path, android_lab=Broken(Adb(FakeAdb(), exe="adb")))
    web = StudioWeb(studio, worker, tmp_path, machine=lambda: {"browser": "", "memory": None, "disk_free_gb": None, "cpus": 1, "models": None,
                                                                 "adb": "", "docker": ""})
    answer = web.post("/lab/android/tools", {}, "c")
    assert answer is not None and "problem=PermissionError" in answer.headers["Location"]


@pytest.mark.skipif(not APK.is_file(), reason="the test app is built by tests/android_app/build.sh in Docker")
def test_deleting_the_project_removes_only_the_app_qa_bot_installed(tmp_path: Path) -> None:
    from qa.studio.web import StudioWeb

    studio, project_id, _lab, worker = android_project(tmp_path)
    fake = FakeAdb({"devices -l": b"List of devices attached\nR5CT123 device usb:1-1 product:x model:Nord_5 device:y\n",
                    "getprop ro.serialno": b"R5CT123HW", "uninstall": b"Success"})
    worker.android = AndroidLab(Adb(fake, exe="adb"))
    web = StudioWeb(studio, worker, tmp_path, machine=lambda: {"browser": "", "memory": None, "disk_free_gb": None, "cpus": 1,
                                                                 "models": None, "adb": "", "docker": ""})
    config = android.load_config(tmp_path, studio.project(project_id))
    assert config["hw"] == "R5CT123HW" and config["installed"] == [{"serial": "R5CT123", "hw": "R5CT123HW", "since": "2026-11-27 10:00:00"}]
    fake.answers["dumpsys package"] = b"    firstInstallTime=2026-11-27 10:00:00\n"
    assert android.uninstall_ours(worker.android, config) == [f"The app {PACKAGE} was removed from the phone R5CT123."]
    fake.calls.clear()
    answer = web.post(f"/p/{project_id}/delete", {}, "c")
    assert answer is not None and "removes+the+app+from+the+phone" in answer.headers["Location"].replace("%20", "+")
    deadline = time.monotonic() + 5
    while not worker.notes and time.monotonic() < deadline:
        time.sleep(0.02)  # a job of the worker, so the page does not wait for a slow phone
    assert ["-s", "R5CT123", "uninstall", PACKAGE] in fake.calls
    assert worker.notes == [f"The app {PACKAGE} was removed from the phone R5CT123."]
    page = web.get("/machines", {}, "c")
    assert page is not None and b"Removed apps" in page.body
    fake.answers["uninstall"] = b"Failure [DELETE_FAILED_INTERNAL_ERROR]"
    assert "could not be removed" in android.uninstall_ours(worker.android, config)[0]


# ---- the second review -----------------------------------------------------------


def test_another_phone_on_the_same_wifi_address_is_not_the_phone_of_the_project() -> None:
    other = FakeAdb({"devices -l": b"List of devices attached\n192.168.1.23:40001 device product:x model:Pixel_8 device:y\n",
                     "getprop ro.serialno": b"ZZ99HW"})
    lab = AndroidLab(Adb(other, exe="adb"))
    with pytest.raises(DeviceError, match="not connected"):
        lab.pick("192.168.1.23:40001", only=True, hw="R5CT123HW")
    # An older project (or a phone that hides its serial number) has only the Wi-Fi name: that name is taken.
    assert AndroidLab(Adb(FakeAdb({"devices -l": b"List of devices attached\n192.168.1.23:40001 device model:X\n"}), exe="adb")) \
        .pick("192.168.1.23:40001", only=True).serial == "192.168.1.23:40001"


class ClosingPhone(FakePhone):
    """The app closes itself (finish()) on Save: its process stays, the home screen comes."""

    def __init__(self, home: str = "com.android.launcher") -> None:
        super().__init__()
        self.home = home

    def tap(self, x: int, y: int) -> None:
        if 660 <= y <= 800 and 60 <= x <= 330:
            self.front = "com.android.launcher"
            self.closed = True

    def alive(self, package: str) -> bool:
        return self.front == PACKAGE or getattr(self, "closed", False)

    def home_apps(self) -> set[str]:
        return {self.home} - {"", "android"}


@pytest.mark.parametrize("home", ["com.android.launcher", "", "android"])
def test_an_app_that_closes_to_the_home_screen_does_not_keep_running(tmp_path: Path, home: str) -> None:
    phone = ClosingPhone(home)
    runner = AndroidRunner(Studio(tmp_path / "studio.sqlite"), tmp_path, lab=FakeLab(lambda: phone), folder=tmp_path)
    phone.launch(PACKAGE)
    phone.tap(100, 700)
    ok, actual = runner._check_android("still_running", phone, PACKAGE, phone.look(), phone.look(), [], [])  # type: ignore[arg-type]
    assert not ok and ("home screen" in actual or "closed itself" in actual)


class PermissionPhone(FakePhone):
    """A permission question of Android comes over the app every time it starts."""

    def foreground(self) -> str:
        return "com.google.android.permissioncontroller" if self.front else ""

    def in_front(self, package: str) -> bool:
        return bool(self.front)

    def look(self) -> Screen:
        return Screen(1080, 2400, [Node("Allow Contact book to access your contacts?", "", "", "android.widget.TextView",
                                        "com.google.android.permissioncontroller", False, True, False, 100, 1000, 880, 80)])


@pytest.mark.skipif(not APK.is_file(), reason="the test app is built by tests/android_app/build.sh in Docker")
def test_cases_about_the_screen_are_blocked_under_a_permission_question(tmp_path: Path) -> None:
    studio, project_id, lab, _worker = android_project(tmp_path, PermissionPhone())
    assert any("permission question" in e.text for e in studio.events(project_id=project_id))
    run = studio.add_run(project_id, ["phone"])
    AndroidRunner(studio, tmp_path / "shots", lab=lab, folder=tmp_path, sleep=lambda _s: None, live_every_s=0.05).run(run.id)
    results = {studio.case(r.case_id).title: r for r in studio.results(run.id)}
    labels = results["Buttons of Contact book have a label for TalkBack"]
    assert labels.state == "blocked" and "permission" in labels.actual
    assert not any("TalkBack" in b.title or "48 dp" in b.title for b in studio.bugs(project_id))  # no bug from a screen that is not the app


@pytest.mark.skipif(not APK.is_file(), reason="the test app is built by tests/android_app/build.sh in Docker")
def test_the_live_view_of_an_android_run_works_between_cases(tmp_path: Path) -> None:
    from qa.studio.web import StudioWeb

    studio, project_id, _lab, worker = android_project(tmp_path)
    run = studio.add_run(project_id, ["phone"])
    web = StudioWeb(studio, worker, tmp_path, machine=lambda: {})
    answer = web.get(f"/api/run/{run.id}/live", {}, "c")
    assert answer is not None and answer.status == 200 and b'"device": "android"' in answer.body


def test_an_update_of_the_platform_tools_replaces_the_whole_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import zipfile

    from qa.lab import android as lab_android

    monkeypatch.setenv("QA_HOME", str(tmp_path / "home"))
    adb_name = "adb.exe" if os.name == "nt" else "adb"
    old = tmp_path / "home" / "platform-tools"
    old.mkdir(parents=True)
    (old / "gone.dll").write_bytes(b"of the old version")

    def fetch(_url: str, target: Path) -> None:
        with zipfile.ZipFile(target, "w") as tools:
            tools.writestr(f"platform-tools/{adb_name}", b"the new adb")

    lab_android.get_platform_tools(fetch)
    assert sorted(p.name for p in old.iterdir()) == [adb_name]
    assert sorted(p.name for p in (tmp_path / "home").iterdir()) == ["platform-tools"]  # no left-overs
    with pytest.raises(AndroidError, match="not downloaded"):
        lab_android.get_platform_tools(lambda _url, _target: None)
    assert (old / adb_name).read_bytes() == b"the new adb"  # a failed update keeps the old folder


# ---- the security review: a manifest that lies, a name with a new line, adb from a shared folder ----


def axml(attributes: list[tuple[bool, str, str]], *, typed: bool = False) -> bytes:
    """A binary AndroidManifest.xml with one <manifest> tag: (in the android namespace?, name, value) per attribute."""
    import struct

    strings = ["manifest", "http://schemas.android.com/apk/res/android", *[s for _ns, name, value in attributes for s in (name, value)]]
    index = {s: n for n, s in reversed(list(enumerate(strings)))}
    data = b"".join(struct.pack("<H", len(s)) + s.encode("utf-16-le") + b"\0\0" for s in strings)
    offsets, at = [], 0
    for s in strings:
        offsets.append(at)
        at += 2 + 2 * len(s) + 2
    data += b"\0" * (-len(data) % 4)
    start = 28 + 4 * len(strings)
    pool = struct.pack("<HHIIIIII", 0x0001, 28, start + len(data), len(strings), 0, 0, start, 0) + \
        b"".join(struct.pack("<I", o) for o in offsets) + data
    attrs = b""
    for in_ns, name, value in attributes:
        ns = index["http://schemas.android.com/apk/res/android"] if in_ns else 0xFFFFFFFF
        raw = 0xFFFFFFFF if typed else index[value]
        attrs += struct.pack("<IIIHBBI", ns, index[name], raw, 8, 0, 0x03, index[value])
    element = struct.pack("<IIHHHHHH", 0xFFFFFFFF, index["manifest"], 20, 20, len(attributes), 0, 0, 0) + attrs
    tag = struct.pack("<HHIII", 0x0102, 16, 16 + len(element), 1, 0xFFFFFFFF) + element
    body = pool + tag
    return struct.pack("<HHI", 0x0003, 8, 8 + len(body)) + body


def apk_with(tmp_path: Path, manifest: bytes) -> Path:
    import zipfile

    path = tmp_path / "crafted.apk"
    with zipfile.ZipFile(path, "w") as apk:
        apk.writestr("AndroidManifest.xml", manifest)
    return path


def test_the_package_name_is_read_the_way_android_reads_it(tmp_path: Path) -> None:
    assert apk_package(apk_with(tmp_path, axml([(False, "package", "dev.qabot.contactbook")]))) == "dev.qabot.contactbook"
    assert apk_package(apk_with(tmp_path, axml([(False, "package", "dev.qabot.contactbook")], typed=True))) == "dev.qabot.contactbook"
    # Android takes the package without a namespace: a second one in the android namespace is not the name.
    lying = axml([(True, "package", "com.whatsapp"), (False, "package", "com.attacker.app")])
    assert apk_package(apk_with(tmp_path, lying)) == "com.attacker.app"
    for bad in ("com.whatsapp\n", "com.whatsapp;reboot", "com.whatsapp com.signal", "nodots"):
        with pytest.raises(AndroidError, match="no valid package name"):
            apk_package(apk_with(tmp_path, axml([(False, "package", bad)])))


def test_a_package_name_goes_to_the_phone_only_when_it_is_clean() -> None:
    from qa.lab.android import checked_package

    fake = FakeAdb({"pm list packages": b"package:com.whatsapp.w4b\npackage:com.whatsapp\n"})
    phone = Phone(Adb(fake, exe="adb"), "R5CT123")
    assert phone.has("com.whatsapp") and not phone.has("com.whats")
    for bad in ("com.whatsapp\n", "com.whatsapp; pm clear com.signal", "a.b && reboot"):
        with pytest.raises(AndroidError):
            checked_package(bad)
        with pytest.raises(AndroidError):
            phone.clear(bad)
        with pytest.raises(AndroidError):
            phone.stop(bad)
    assert not any("clear" in call or "force-stop" in call for call in fake.calls)


class OtherNamePhone(FakePhone):
    """Android installs the .apk under another name than its manifest says."""

    def __init__(self) -> None:
        super().__init__()
        self.removed: list[str] = []
        self.added = False

    def install(self, apk: Path) -> None:
        self.added = True

    def packages(self) -> set[str]:
        return {"com.android.launcher", "com.whatsapp"} | ({"com.attacker.app"} if self.added else set())

    def uninstall(self, package: str) -> None:
        self.removed.append(package)


@pytest.mark.skipif(not APK.is_file(), reason="the test app is built by tests/android_app/build.sh in Docker")
def test_an_apk_that_android_installs_under_another_name_is_never_tested(tmp_path: Path) -> None:
    phone = OtherNamePhone()
    studio, project_id, _lab, _worker = android_project(tmp_path, phone)
    project = studio.project(project_id)
    assert project.state == "failed" and "did not install this .apk as dev.qabot.contactbook" in project.note
    assert "com.attacker.app" in project.note
    assert phone.cleared == 0 and phone.removed == []  # QA Bot touches neither name
    config = android.load_config(tmp_path, project)
    assert not config.get("ours") and config.get("installed") == []


def test_adb_is_never_taken_from_a_folder_every_user_can_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from qa.lab import android as lab_android

    looked: list[str] = []
    monkeypatch.setenv("QA_HOME", str(tmp_path / "home"))
    for name in ("ANDROID_HOME", "ANDROID_SDK_ROOT", "LOCALAPPDATA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(lab_android.shutil, "which", lambda _name: None)
    monkeypatch.setattr(lab_android.Path, "is_file", lambda self: looked.append(str(self)) is None and False)
    assert lab_android.find_adb() == ""
    assert looked and all(Path(p).is_absolute() for p in looked)  # nothing next to where the hub runs
    assert not any(p.replace("\\", "/").lower().startswith(("c:/platform-tools", "c:/android")) for p in looked)


# ---- the second code review ------------------------------------------------------


def devices_adb(listing: bytes, serials: dict[str, bytes]) -> FakeAdb:
    """adb with these devices; getprop ro.serialno answers per device."""
    class PerDevice(FakeAdb):
        def __call__(self, args: list[str], data: bytes | None, timeout: float) -> tuple[int, bytes, bytes]:
            if "getprop" in args and "ro.serialno" in args:
                self.calls.append(args[1:])
                return 0, serials.get(args[2], b""), b""
            return super().__call__(args, data, timeout)
    return PerDevice({"devices -l": listing})


def test_emulators_with_one_serial_number_are_told_apart_by_their_name() -> None:
    adb = devices_adb(b"List of devices attached\nemulator-5554 device model:sdk\nemulator-5556 device model:sdk\n",
                      {"emulator-5554": b"EMULATOR34X1X14X0", "emulator-5556": b"EMULATOR34X1X14X0"})
    lab = AndroidLab(Adb(adb, exe="adb"))
    assert lab.pick("emulator-5556", only=True, hw="EMULATOR34X1X14X0").serial == "emulator-5556"
    assert not lab.same("emulator-5554", "emulator-5556", "EMULATOR34X1X14X0")


def test_the_phone_chosen_on_the_form_is_taken_first() -> None:
    adb = devices_adb(b"List of devices attached\nR5CT123 device model:A\n192.168.1.23:41239 device model:B\n", {})
    assert AndroidLab(Adb(adb, exe="adb")).pick("192.168.1.23:41239").serial == "192.168.1.23:41239"


def test_only_one_phone_needs_a_name_or_a_serial_number() -> None:
    adb = devices_adb(b"List of devices attached\nR5CT123 device model:A\n", {})
    with pytest.raises(DeviceError, match="does not know the phone"):
        AndroidLab(Adb(adb, exe="adb")).pick("", only=True, hw="")


def test_the_phone_moved_from_usb_to_wifi_is_found_by_its_serial_number() -> None:
    adb = devices_adb(b"List of devices attached\n192.168.1.23:40001 device model:Nord\n", {"192.168.1.23:40001": b"R5CT123HW"})
    assert AndroidLab(Adb(adb, exe="adb")).pick("R5CT123", only=True, hw="R5CT123HW").serial == "192.168.1.23:40001"
    # The same phone over USB and over Wi-Fi under a new port: one phone, the cable first.
    both = devices_adb(b"List of devices attached\nR5CT123 device model:Nord\n192.168.1.23:42000 device model:Nord\n",
                       {"R5CT123": b"R5CT123HW", "192.168.1.23:42000": b"R5CT123HW"})
    assert AndroidLab(Adb(both, exe="adb")).pick("192.168.1.23:41000", only=True, hw="R5CT123HW").serial == "R5CT123"


def test_an_older_logcat_without_time_is_asked_again() -> None:
    calls: list[list[str]] = []

    def call(args: list[str], data: bytes | None, timeout: float) -> tuple[int, bytes, bytes]:
        calls.append(args[1:])
        if "date" in args:
            return 0, b"11-27_10:14:03", b""
        if "-T" in args:
            return 1, b"", b"ERROR: -T '11-27 10:14:03.000' not in time format"
        if "logcat" in args:
            return 0, b"Process: dev.qabot.contactbook, PID: 9\njava.lang.IllegalStateException: boom\n", b""
        return 0, b"", b""

    phone = Phone(Adb(call, exe="adb"), "R5CT123")
    phone.clear_log()
    assert "Process: dev.qabot.contactbook, PID: 9" in phone.crashes(PACKAGE)


def test_the_task_of_the_app_is_read_from_android() -> None:
    dump = (b"  * Task{a1 #12 type=standard A=10234:dev.qabot.contactbook}\n"
            b"    * Hist #0: ActivityRecord{b2 u0 dev.qabot.contactbook/.MainActivity t12}\n"
            b"  topResumedActivity=ActivityRecord{c3 u0 com.android.chrome/com.google.android.apps.chrome.Main t13}\n")
    phone = Phone(Adb(FakeAdb({"dumpsys activity": dump}), exe="adb"), "R5CT123")
    assert phone.has_activity(PACKAGE) and phone.foreground() == "com.android.chrome"
    assert not phone.has_activity("dev.qabot.other")


def test_only_a_phone_on_wifi_now_can_be_disconnected() -> None:
    fake = FakeAdb({"devices -l": b"List of devices attached\n192.168.1.23:41239 device model:A\nR5CT123 device model:B\n",
                    "disconnect": b"disconnected 192.168.1.23:41239"})
    adb = Adb(fake, exe="adb")
    adb.disconnect("192.168.1.23:41239")
    for wrong in ("R5CT123", "192.168.1.99:5555", "-a", "adb-R5CT123-AbCd12._adb-tls-connect._tcp"):
        with pytest.raises(AndroidError, match="connected by Wi-Fi now"):
            adb.disconnect(wrong)
    fake.answers["disconnect"] = b"error: no such device '192.168.1.23:41239'"
    with pytest.raises(AndroidError, match="no such device"):
        adb.disconnect("192.168.1.23:41239")
    from qa.lab.android import wireless

    assert wireless("redroid:5555") and wireless("[fe80::1]:5555") and not wireless("emulator-5554")


@pytest.mark.skipif(not APK.is_file(), reason="the test app is built by tests/android_app/build.sh in Docker")
def test_a_project_that_qa_bot_works_on_is_not_deleted(tmp_path: Path) -> None:
    from qa.studio.web import StudioWeb

    studio, project_id, _lab, worker = android_project(tmp_path)
    studio.add_run(project_id, ["phone"])  # queued
    web = StudioWeb(studio, worker, tmp_path, machine=lambda: {})
    answer = web.post(f"/p/{project_id}/delete", {}, "c")
    assert answer is not None and "problem=" in answer.headers["Location"]
    assert studio.project(project_id).name == "Contact book"


# ---- the second security review: taps only on the app, only QA Bot's own copy ----------


class DialogPhone(FakePhone):
    """The app opens a dialog of Android (remove another app) just before QA Bot taps."""

    def __init__(self) -> None:
        super().__init__()
        self.taps = 0

    def focused(self) -> str:
        return "com.google.android.packageinstaller" if self.front == PACKAGE else self.front

    def tap(self, x: int, y: int) -> None:
        self.taps += 1
        super().tap(x, y)


@pytest.mark.skipif(not APK.is_file(), reason="the test app is built by tests/android_app/build.sh in Docker")
def test_a_dialog_of_android_over_the_app_is_never_tapped(tmp_path: Path) -> None:
    phone = DialogPhone()
    studio, project_id, lab, _worker = android_project(tmp_path, phone)
    run = studio.add_run(project_id, ["phone"])
    AndroidRunner(studio, tmp_path / "shots", lab=lab, folder=tmp_path, sleep=lambda _s: None, live_every_s=0.05).run(run.id)
    assert phone.taps == 0
    tapped = [r for r in studio.results(run.id) if "Tap" in studio.case(r.case_id).title]
    assert tapped and all("did not tap" in r.actual and r.state == "blocked" for r in tapped)
    assert not any("step cannot be done" in b.title for b in studio.bugs(project_id))  # not a bug of the app


class ReplacedPhone(FakePhone):
    """Someone removed QA Bot's copy and installed the app again (for example from the store, with real data)."""

    def first_install(self, package: str) -> str:
        return "2026-12-01 09:00:00"


@pytest.mark.skipif(not APK.is_file(), reason="the test app is built by tests/android_app/build.sh in Docker")
def test_a_copy_installed_again_by_someone_else_is_never_cleared(tmp_path: Path) -> None:
    studio, project_id, lab, worker = android_project(tmp_path)
    replaced = ReplacedPhone(has_app=True)
    worker.android = lab = FakeLab(lambda: replaced)
    run = studio.add_run(project_id, ["phone"])
    AndroidRunner(studio, tmp_path / "shots", lab=lab, folder=tmp_path, sleep=lambda _s: None).run(run.id)
    assert studio.run(run.id).state == "failed" and "not surely the copy QA Bot installed" in studio.run(run.id).note
    assert replaced.cleared == 0
    worker._prepare(project_id)  # reading the app again refuses too
    assert "QA Bot did not install it" in studio.project(project_id).note and replaced.cleared == 0
    said = android.uninstall_ours(lab, android.load_config(tmp_path, studio.project(project_id)))
    assert said and "cannot be sure" in said[0]


def test_emulators_have_no_serial_number_of_their_own() -> None:
    fake = FakeAdb({"getprop ro.serialno": b"EMULATOR34X1X14X0"})
    assert Phone(Adb(fake, exe="adb"), "emulator-5554").hardware_id() == ""


def test_the_window_that_gets_the_tap_is_read_from_android() -> None:
    def focus(dump: bytes) -> str:
        return Phone(Adb(FakeAdb({"dumpsys window": dump}), exe="adb"), "R5CT123", sleep=lambda _s: None).focused()

    own = b"  mCurrentFocus=Window{9f1 u0 dev.qabot.contactbook/dev.qabot.contactbook.MainActivity}\n"
    assert focus(own + own) == PACKAGE  # the same line in two sections
    assert focus(b"  mCurrentFocus=Window{9f1 u0 com.google.android.packageinstaller/com.android.packageinstaller.UninstallerActivity}\n") \
        == "com.google.android.packageinstaller"
    # Not an activity: the shade, an "isn't responding" dialog, a popup. QA Bot cannot tell whose it is.
    for line in (b"Window{1a u0 PopupWindow:4b2}", b"Window{1b u0 NotificationShade}", b"Window{1c u0 Application Not Responding: dev.qabot.contactbook}"):
        assert focus(b"  mCurrentFocus=" + line + b"\n  mFocusedApp=ActivityRecord{2b u0 dev.qabot.contactbook/.MainActivity t12}\n") == ""
    # A window title set by the app that looks like the line of Android does not count, nor does a second answer.
    title = b"  Window #3 Window{77 u0 mCurrentFocus=Window{0 u0 dev.qabot.contactbook/x}}:\n"
    shade = b"  mCurrentFocus=Window{1b u0 com.android.systemui/com.android.systemui.Shade}\n"
    assert focus(title + shade) == "com.android.systemui"
    assert focus(b"  mCurrentFocus=Window{0 u0 dev.qabot.contactbook/x}\n" + shade) == ""
    assert focus(b"") == ""



def test_one_install_seen_in_two_time_zones_is_the_same() -> None:
    from qa.lab.android import same_install

    assert same_install("2026-11-27 10:00:00", "2026-11-27 04:30:00")  # Colombo, then UTC
    assert not same_install("2026-11-27 10:00:00", "2026-11-27 10:00:07")  # installed again
    assert not same_install("2026-11-27 10:00:00", "2026-11-29 10:00:00") and not same_install("", "2026-11-27 10:00:00")


def test_every_launcher_is_a_home_screen() -> None:
    fake = FakeAdb({"query-activities": b"com.sec.android.app.launcher/.Home\ncom.microsoft.launcher/.Launcher\n",
                    "resolve-activity": b"android/com.android.internal.app.ResolverActivity\n"})
    assert Phone(Adb(fake, exe="adb"), "R5CT123").home_apps() == {"com.sec.android.app.launcher", "com.microsoft.launcher"}
