"""QA Bot's virtual Android phone (src/qa/lab/emulator.py): getting it, starting it, testing on it.

No test here downloads anything or starts the real emulator, except the last one, which runs
only with QA_EMULATOR=1 and QA_REAL_HOME=1 on a machine where the virtual phone is set up.
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest

from qa.lab import emulator
from qa.lab.android import Adb, AndroidError, Device, Phone
from qa.lab.emulator import SERIAL, Emulator, Package, find_package, unpack
from qa.studio import android
from qa.studio.android import AndroidLab
from qa.studio.db import Studio
from qa.studio.worker import Worker
from tests.test_android import APK, PACKAGE, FakeAdb, FakePhone

LIST = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<sdk:sdk-repository xmlns:sdk="http://schemas.android.com/sdk/android/repo/repository2/03">
<channel id="channel-0">stable</channel><channel id="channel-2">dev</channel>
<remotePackage path="emulator"><revision><major>37</major><minor>4</minor><micro>2</micro></revision><channelRef ref="channel-2"/>
<archives><archive><complete><size>1</size><checksum type="sha1">%(sha)s</checksum><url>emulator-windows_x64-dev.zip</url></complete>
<host-os>windows</host-os></archive></archives></remotePackage>
<remotePackage path="emulator"><revision><major>37</major><minor>3</minor><micro>10</micro></revision><channelRef ref="channel-0"/>
<archives>
<archive><complete><size>456613348</size><checksum type="sha1">%(sha)s</checksum><url>emulator-linux_x64-16970787.zip</url></complete>
<host-os>linux</host-os></archive>
<archive><complete><size>456613348</size><checksum type="sha1">%(sha)s</checksum><url>emulator-windows_x64-16970787.zip</url></complete>
<host-os>windows</host-os></archive></archives></remotePackage>
<remotePackage path="system-images;android-34;google_apis;x86_64"><revision><major>14</major></revision><channelRef ref="channel-0"/>
<archives><archive><complete><size>1563721130</size><checksum type="sha1">%(sha)s</checksum><url>x86_64-34_r14.zip</url></complete>
</archive></archives></remotePackage>
</sdk:sdk-repository>""" % {b"sha": b"7599293267e61ce67423f87848ff8219da09258b"}


def test_the_stable_packages_are_read_from_the_list_of_google() -> None:
    package = find_package(LIST, "emulator", emulator.REPOSITORY, "windows")
    assert package == Package("emulator", "37.3.10", emulator.REPOSITORY + "emulator-windows_x64-16970787.zip", 456613348,
                              "7599293267e61ce67423f87848ff8219da09258b")  # never the dev version
    image = find_package(LIST, emulator.IMAGE, emulator.REPOSITORY + "sys-img/google_apis/")
    assert image.url.endswith("sys-img/google_apis/x86_64-34_r14.zip") and image.version == "14"
    with pytest.raises(AndroidError, match="no stable"):
        find_package(LIST, "emulator", emulator.REPOSITORY, "macosx")
    bad = LIST.replace(b"emulator-windows_x64-16970787.zip", b"../../evil.zip")
    with pytest.raises(AndroidError, match="strange"):
        find_package(bad, "emulator", emulator.REPOSITORY, "windows")


def zip_with(path: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as out:
        for name, data in files.items():
            out.writestr(name, data)
    return path


def test_a_package_is_unpacked_as_a_whole_and_only_inside_its_folder(tmp_path: Path) -> None:
    target = tmp_path / "sdk" / "emulator"
    target.mkdir(parents=True)
    (target / "old.dll").write_bytes(b"of the old version")
    archive = zip_with(tmp_path / "e.zip", {"emulator/emulator.exe": b"new", "emulator/lib/qemu.dll": b"q", "emulator/../../evil.txt": b"no",
                                            "other/x.txt": b"not of it"})
    unpack(archive, "emulator", target)
    assert sorted(p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()) == ["emulator.exe", "lib/qemu.dll"]
    assert not (tmp_path / "evil.txt").exists() and sorted(p.name for p in (tmp_path / "sdk").iterdir()) == ["emulator"]
    with pytest.raises(AndroidError, match="no x86_64 folder"):
        unpack(archive, "x86_64", tmp_path / "sdk" / "image")


class Answer(io.BytesIO):
    def __enter__(self) -> Answer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def test_a_download_must_match_the_size_and_checksum_of_google(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = b"the emulator" * 1000
    good = Package("emulator", "1", "https://dl.google.com/x.zip", len(data), hashlib.sha1(data).hexdigest())  # noqa: S324
    monkeypatch.setattr(emulator.urllib.request, "urlopen", lambda *_a, **_k: Answer(data))
    seen: list[int] = []
    emulator.download(good, tmp_path / "x.zip", seen.append)
    assert (tmp_path / "x.zip").read_bytes() == data and seen[-1] == len(data)
    with pytest.raises(AndroidError, match="checksum"):
        emulator.download(Package("emulator", "1", good.url, len(data), "0" * 40), tmp_path / "y.zip")
    with pytest.raises(AndroidError, match="bigger than Google says"):
        emulator.download(Package("emulator", "1", good.url, 10, good.sha1), tmp_path / "z.zip")


def test_getting_the_virtual_phone_makes_it_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(emulator, "find_adb", lambda: "adb")  # no platform-tools download in a test
    lists = {emulator.EMULATOR_LIST: LIST, emulator.IMAGE_LIST: LIST}
    exe = "emulator/emulator.exe" if os.name == "nt" else "emulator/emulator"

    def fetch(package: Package, target: Path, progress: Any) -> None:
        progress(package.size // 2)
        zip_with(target, {exe: b"exe", "x86_64/system.img": b"img", "x86_64/build.prop": b"ro.build.version.release=14"})

    virtual = Emulator(lambda: Adb(FakeAdb(), exe="adb"))
    assert not virtual.installed() and virtual.summary()["state"] == "missing"
    virtual.get(fetch_list=lists.__getitem__, fetch=fetch)
    assert virtual.installed() and virtual.progress.finished and not virtual.progress.error
    config = (emulator.avd_folder() / "qa-phone.avd" / "config.ini").read_text(encoding="utf-8")
    assert "hw.lcd.width=1080" in config and "image.sysdir.1=system-images/android-34/google_apis/x86_64/" in config
    assert f"path={emulator.avd_folder() / 'qa-phone.avd'}" in (emulator.avd_folder() / "qa-phone.ini").read_text(encoding="utf-8")
    calls: list[str] = []
    virtual.get(fetch_list=lists.__getitem__, fetch=lambda p, t, g: calls.append(p.path))
    assert calls == []  # the same versions are not downloaded again


def installed_phone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(emulator, "find_adb", lambda: "adb")
    exe = emulator.emulator_path()
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"exe")
    emulator.image_folder().mkdir(parents=True)
    (emulator.image_folder() / "system.img").write_bytes(b"img")
    emulator.write_avd()


def done(code: int, out: bytes) -> Any:
    return lambda *_a, **_k: subprocess.CompletedProcess([], code, out, b"")


def test_the_emulator_says_what_is_missing_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    off = Emulator(lambda: Adb(FakeAdb(), exe="adb"), run=done(1, b"accel:\n1\nWHPX(10.0.26300) is not installed or not enabled.\naccel\n"))
    ok, said = off.accel()
    if os.name == "nt":
        assert not ok and "Windows Hypervisor Platform is off" in said and "HypervisorPlatform" in said
    else:
        assert not ok and "cannot use a hypervisor" in said
    with pytest.raises(AndroidError, match="hypervisor|Hypervisor"):
        off.start()
    on = Emulator(lambda: Adb(FakeAdb(), exe="adb"), run=done(0, b"accel:\n0\nWHPX(10.0.26300) is installed and usable.\naccel\n"))
    assert on.accel() == (True, "WHPX(10.0.26300) is installed and usable.")


class FakeProcess:
    def __init__(self, args: list[str], **_kw: Any) -> None:
        self.args = args
        self.killed = False

    def poll(self) -> int | None:
        return None

    def kill(self) -> None:
        self.killed = True


def test_the_virtual_phone_starts_without_a_window_and_is_made_ready_for_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    fake = FakeAdb()
    started: list[FakeProcess] = []

    def popen(args: list[str], **kw: Any) -> FakeProcess:
        started.append(FakeProcess(args, **kw))
        fake.answers.update({"devices -l": b"List of devices attached\nemulator-5554 device product:sdk model:sdk_gphone64 device:emu64x\n",
                             "getprop sys.boot_completed": b"1", "emu avd name": b"qa-phone\r\nOK\r\n"})
        return started[-1]

    virtual = Emulator(lambda: Adb(fake, exe="adb"), run=done(0, b"accel:\n0\nWHPX is installed and usable.\naccel"), popen=popen,
                       sleep=lambda _s: None)
    assert virtual.state() == "off"
    virtual.ensure()
    assert virtual.state() == "ready" and len(started) == 1
    args = started[0].args
    assert args[1:5] == ["-avd", "qa-phone", "-port", "5554"] and "-no-window" in args and "-wipe-data" not in args
    assert ["-s", SERIAL, "shell", "settings", "put", "global", "window_animation_scale", "0"] in fake.calls
    virtual.ensure()
    assert len(started) == 1  # already on: not started again


def test_the_list_gives_the_full_archive_for_this_processor() -> None:
    sha = "7599293267e61ce67423f87848ff8219da09258b"
    listed = f"""<?xml version="1.0"?><sdk:sdk-repository xmlns:sdk="x"><remotePackage path="emulator">
<revision><major>37</major></revision><channelRef ref="channel-0"/><archives>
<archive><complete><size>1</size><checksum>{sha}</checksum><url>emulator-linux_aarch64.zip</url></complete>
<host-os>linux</host-os><host-arch>aarch64</host-arch></archive>
<archive><complete><size>2</size><checksum>{sha}</checksum><url>emulator-linux_x64.zip</url></complete>
<patches><patch><size>3</size><checksum>{sha}</checksum><url>emulator-patch.zip</url></patch></patches>
<host-os>linux</host-os><host-arch>x64</host-arch></archive>
</archives></remotePackage></sdk:sdk-repository>""".encode()
    x64 = find_package(listed, "emulator", emulator.REPOSITORY, "linux", "x64")
    assert x64.url.endswith("emulator-linux_x64.zip") and x64.size == 2  # never the patch, never the other processor
    assert find_package(listed, "emulator", emulator.REPOSITORY, "linux", "aarch64").url.endswith("emulator-linux_aarch64.zip")
    with pytest.raises(AndroidError, match="cannot be read"):
        find_package(b"<html><body>Sign in to the Wi-Fi</body>", "emulator", emulator.REPOSITORY, "linux", "x64")


def test_a_failed_download_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(emulator, "find_adb", lambda: "adb")
    virtual = Emulator(lambda: Adb(FakeAdb(), exe="adb"))
    with pytest.raises(AndroidError):
        virtual.get(fetch_list=lambda _url: b"<html>a proxy page")
    assert virtual.progress.error and not virtual.progress.working


OTHER_EMULATOR = b"List of devices attached\nemulator-5554 device product:sdk model:Pixel_8 device:emu64x\n"


def test_an_emulator_of_yours_on_the_same_port_is_never_touched(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    fake = FakeAdb({"devices -l": OTHER_EMULATOR, "emu avd name": b"Pixel_8_API_34\r\nOK\r\n"})
    virtual = Emulator(lambda: Adb(fake, exe="adb"), run=done(0, b"accel:\n0\nWHPX is usable.\naccel"), popen=FakeProcess, sleep=lambda _s: None)
    assert virtual.state() == "other"
    with pytest.raises(AndroidError, match="not QA Bot's phone"):
        virtual.start()
    with pytest.raises(AndroidError, match="not QA Bot's phone"):
        virtual.stop()
    assert not any("kill" in call for call in fake.calls)
    lab = AndroidLab(Adb(fake, exe="adb"), virtual=virtual)
    assert [d["serial"] for d in lab.check()["devices"]] == [SERIAL]  # shown as a device of yours
    assert lab.pick("R5CT123").serial == SERIAL  # yours, so a phone-of-yours project may fall back to it


def test_a_phone_of_yours_never_falls_back_to_the_virtual_phone(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    fake = FakeAdb({"devices -l": b"List of devices attached\nemulator-5554 device model:sdk\n", "emu avd name": b"qa-phone\r\nOK\r\n"})
    lab = AndroidLab(Adb(fake, exe="adb"), virtual=Emulator(lambda: Adb(fake, exe="adb")))
    with pytest.raises(android.DeviceError, match="No Android device"):
        lab.pick("R5CT123", hw="R5CT123")
    assert lab.pick(SERIAL, only=True).serial == SERIAL


def test_only_the_flag_makes_a_project_virtual() -> None:
    assert not android.is_virtual({"serial": SERIAL, "ours": True})  # an older project on an emulator of yours
    assert android.is_virtual({"serial": SERIAL, "virtual": True})


def test_a_reset_that_cannot_stop_the_phone_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    fake = FakeAdb({"devices -l": b"List of devices attached\nemulator-5554 device model:sdk\n", "emu avd name": b"qa-phone\r\nOK\r\n",
                    "getprop sys.boot_completed": b"1"})
    started: list[FakeProcess] = []

    def popen(args: list[str], **kw: Any) -> FakeProcess:
        started.append(FakeProcess(args, **kw))
        return started[-1]

    now = [0.0]
    virtual = Emulator(lambda: Adb(fake, exe="adb"), run=done(0, b"accel:\n0\nWHPX is usable.\naccel"), popen=popen,
                       sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0])
    with pytest.raises(AndroidError, match="does not stop"):
        virtual.reset()  # the phone stays in the list of adb: never "fresh again"
    assert started == []
    with pytest.raises(AndroidError, match="cannot be made fresh"):
        virtual.start(wipe=True)


def test_the_hypervisor_check_does_not_hold_up_the_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    calls: list[int] = []

    def slow(*_a: Any, **_k: Any) -> Any:
        calls.append(1)
        raise subprocess.TimeoutExpired("emulator", 90)

    virtual = Emulator(lambda: Adb(FakeAdb(), exe="adb"), run=slow)
    first = virtual.summary()
    assert first["accel_checking"] and not first["accel_ok"]
    assert virtual._accel_thread is not None
    virtual._accel_thread.join(5)
    assert "TimeoutExpired" in virtual.summary()["accel"]
    monkeypatch.setattr(emulator, "ACCEL_RETRY_S", 0)  # a no is asked again later, never kept for good
    virtual.accel()
    assert len(calls) == 2


class FakeVirtual:
    """The virtual phone for the hub tests: no emulator."""

    def __init__(self, installed: bool = True, accel_ok: bool = True) -> None:
        self.ensured = 0
        self.actions: list[str] = []
        self._installed, self._accel_ok = installed, accel_ok

    def summary(self) -> dict[str, Any]:
        return {"installed": self._installed, "state": "off", "accel_ok": self._accel_ok,
                "accel": "WHPX is installed and usable." if self._accel_ok else "Windows Hypervisor Platform is off.",
                "progress": {"step": "", "done": 0, "total": 0, "error": "", "working": False, "finished": False}, "serial": SERIAL, "note": ""}

    def ensure(self, say: Any = None) -> None:
        self.ensured += 1

    def ours(self) -> bool:
        return True

    def get_later(self) -> None:
        self.actions.append("get")

    def later(self, action: str) -> None:
        self.actions.append(action)


class VirtualPhone(FakePhone):
    def __init__(self, *, has_app: bool = False) -> None:
        super().__init__(has_app=has_app)
        self.removed: list[str] = []

    def info(self) -> dict[str, str]:
        return {**super().info(), "maker": "Google", "model": "sdk_gphone64_x86_64"}

    def hardware_id(self) -> str:
        return ""  # an emulator has no serial number of its own

    def uninstall(self, package: str) -> None:
        self.removed.append(package)
        self.installed = False


class VirtualLab(AndroidLab):
    def __init__(self, phone: FakePhone, virtual: FakeVirtual) -> None:
        super().__init__(Adb(FakeAdb(), exe="adb"), virtual=virtual)  # type: ignore[arg-type]
        self._phone_now = phone
        self.wanted: list[tuple[str, bool]] = []

    def pick(self, wanted: str = "", *, only: bool = False, hw: str = "") -> Device:
        self.wanted.append((wanted, only))
        return Device(SERIAL, "device", "sdk_gphone64_x86_64")

    def phone(self, serial: str) -> Phone:
        return self._phone_now  # type: ignore[return-value]


def virtual_project(tmp_path: Path, phone: FakePhone, virtual: FakeVirtual) -> tuple[Studio, int, VirtualLab]:
    studio = Studio(tmp_path / "studio.sqlite")
    lab = VirtualLab(phone, virtual)
    worker = Worker(studio, tmp_path, android_lab=lab)
    project = studio.add_project(name="Contact book", url="app:contactbook.apk", description="", devices=["phone"], may_change=True, kind="android")
    target = tmp_path / "apps" / str(project.id) / "contactbook.apk"
    target.parent.mkdir(parents=True)
    shutil.copyfile(APK, target)
    android.save_config(tmp_path, project, {"package": PACKAGE, "serial": SERIAL, "virtual": True, "ours": False})
    worker._prepare(project.id)
    return studio, project.id, lab


@pytest.mark.skipif(not APK.is_file(), reason="the test app is built by tests/android_app/build.sh in Docker")
def test_an_app_is_tested_on_the_virtual_phone_only(tmp_path: Path) -> None:
    virtual = FakeVirtual()
    studio, project_id, lab = virtual_project(tmp_path, VirtualPhone(), virtual)
    assert studio.project(project_id).state == "ready", studio.project(project_id).note
    assert virtual.ensured == 1 and lab.wanted == [(SERIAL, True)]  # started by itself, and never a phone of yours instead
    run = studio.add_run(project_id, ["phone"])
    android.AndroidRunner(studio, tmp_path / "shots", lab=lab, folder=tmp_path, sleep=lambda _s: None, live_every_s=0.05).run(run.id)
    assert studio.run(run.id).state == "done" and virtual.ensured > 1
    result = studio.results(run.id)[0]
    assert "QA Bot's virtual phone" in result.evidence["machine"]


@pytest.mark.skipif(not APK.is_file(), reason="the test app is built by tests/android_app/build.sh in Docker")
def test_an_older_copy_on_the_virtual_phone_is_replaced(tmp_path: Path) -> None:
    phone = VirtualPhone(has_app=True)
    studio, project_id, _lab = virtual_project(tmp_path, phone, FakeVirtual())
    assert studio.project(project_id).state == "ready" and phone.removed == [PACKAGE]
    assert any("older copy" in e.text for e in studio.events(project_id=project_id))


def test_the_test_lab_sets_up_the_virtual_phone(tmp_path: Path) -> None:
    from qa.studio.web import StudioWeb

    studio = Studio(tmp_path / "studio.sqlite")
    missing = FakeVirtual(installed=False)
    worker = Worker(studio, tmp_path, android_lab=AndroidLab(Adb(FakeAdb(), exe="adb"), virtual=missing))  # type: ignore[arg-type]
    machine = {"browser": "", "memory": None, "disk_free_gb": None, "cpus": 1, "models": None, "adb": "", "docker": ""}
    web = StudioWeb(studio, worker, tmp_path, machine=lambda: machine)
    page = web.get("/machines", {}, "c")
    assert page is not None and b"Get the virtual phone (about 2 GB)" in page.body and b"License Agreement" in page.body
    answer = web.post("/lab/android/virtual-get", {}, "c")
    assert answer is not None and "done=" in answer.headers["Location"] and missing.actions == ["get"]
    form = web.get("/test/new", {"kind": "mobile"}, "c")
    assert form is not None and b"not downloaded yet" in form.body
    ready = FakeVirtual()
    worker.android = AndroidLab(Adb(FakeAdb(), exe="adb"), virtual=ready)  # type: ignore[arg-type]
    form = web.get("/test/new", {"kind": "mobile"}, "c")
    assert form is not None and b"QA Bot&#x27;s virtual phone \xc2\xb7 Android 14" in form.body
    for action in ("start", "stop", "reset"):
        web.post(f"/lab/android/virtual-{action}", {}, "c")
    assert ready.actions == ["start", "stop", "reset"]
    worker.android = AndroidLab(Adb(FakeAdb(), exe="adb"), virtual=FakeVirtual(accel_ok=False))  # type: ignore[arg-type]
    page = web.get("/machines", {}, "c")
    assert page is not None and b"Windows Hypervisor Platform is off" in page.body
    again = web.post("/test/new", {"kind": "mobile", "name": "Contacts", "about": "A contact book with names"}, "c")
    assert again is not None and b"Choose the .apk file" in again.body
    assert b'value="Contacts"' in again.body and b"A contact book with names" in again.body  # what you typed stays


def test_the_virtual_choice_of_the_form_is_not_an_adb_name(tmp_path: Path) -> None:
    from qa.studio.web import VIRTUAL_CHOICE, StudioWeb

    studio = Studio(tmp_path / "studio.sqlite")
    worker = Worker(studio, tmp_path, android_lab=AndroidLab(Adb(FakeAdb(), exe="adb"), virtual=FakeVirtual()))  # type: ignore[arg-type]
    web = StudioWeb(studio, worker, tmp_path, machine=lambda: {"browser": "", "memory": None, "disk_free_gb": None, "cpus": 1,
                                                              "models": None, "adb": "", "docker": ""})
    form = web.get("/test/new", {"kind": "mobile"}, "c")
    assert form is not None and f'value="{VIRTUAL_CHOICE}"'.encode() in form.body


# ---- the real thing ----------------------------------------------------------------


@pytest.mark.skipif(os.environ.get("QA_EMULATOR") != "1" or os.environ.get("QA_REAL_HOME") != "1" or not APK.is_file(),
                    reason="needs QA_EMULATOR=1, QA_REAL_HOME=1 and the virtual phone set up (Test lab); it starts the emulator")
def test_the_real_virtual_phone_finds_the_three_faults(tmp_path: Path) -> None:
    studio = Studio(tmp_path / "studio.sqlite")
    worker = Worker(studio, tmp_path)
    project = studio.add_project(name="Contact book", url="app:contactbook.apk", description="", devices=["phone"], may_change=True, kind="android")
    target = tmp_path / "apps" / str(project.id) / "contactbook.apk"
    target.parent.mkdir(parents=True)
    shutil.copyfile(APK, target)
    android.save_config(tmp_path, project, {"package": PACKAGE, "serial": SERIAL, "virtual": True, "ours": False})
    worker._prepare(project.id)
    assert studio.project(project.id).state == "ready", [e.text for e in studio.events(project_id=project.id)]
    run = studio.add_run(project.id, ["phone"])
    android.AndroidRunner(studio, tmp_path / "shots", lab=worker.android, folder=tmp_path).run(run.id)
    titles = {b.title for b in studio.bugs(project.id)}
    print([(r.state, r.actual[:90]) for r in studio.results(run.id)])
    assert {"Tap “Help”: Contact book stops (crash)", "“Save” with every field empty is accepted", "Buttons without a label for TalkBack"} <= titles
