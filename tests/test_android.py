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

    def pick(self, wanted: str = "") -> Device:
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
    assert lab.check(fresh=True) == {"adb": "", "devices": []}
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
    assert not (tmp_path / "home" / "platform-tools.zip").exists()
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
