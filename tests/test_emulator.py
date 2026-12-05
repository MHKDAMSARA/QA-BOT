"""QA Bot's virtual Android phone (src/qa/lab/emulator.py): getting it, starting it, testing on it.

No test here downloads anything or starts the real emulator, except the last one, which runs
only with QA_EMULATOR=1 and QA_REAL_HOME=1 on a machine where the virtual phone is set up.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Iterator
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
    monkeypatch.setattr(emulator, "host_arch", lambda: "x64")  # the same on an ARM computer that runs the tests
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
        return -9 if self.killed else None

    def kill(self) -> None:
        self.killed = True


def fake_time() -> tuple[Any, Any]:
    """A clock that only the fake sleep moves on: waits of minutes take no time."""
    now = [0.0]
    return (lambda s: now.__setitem__(0, now[0] + s)), (lambda: now[0])


def test_the_virtual_phone_starts_without_a_window_and_is_made_ready_for_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    fake = FakeAdb()
    started: list[FakeProcess] = []

    def popen(args: list[str], **kw: Any) -> FakeProcess:
        started.append(FakeProcess(args, **kw))
        fake.answers.update({"devices -l": b"List of devices attached\nemulator-5554 device product:sdk model:sdk_gphone64 device:emu64x\n",
                             "getprop sys.boot_completed": b"1", "emu avd name": b"qa-phone\r\nOK\r\n"})
        return started[-1]

    sleep, clock = fake_time()
    virtual = Emulator(lambda: Adb(fake, exe="adb"), run=done(0, b"accel:\n0\nWHPX is installed and usable.\naccel"), popen=popen,
                       sleep=sleep, clock=clock)
    assert virtual.state() == "off"
    virtual.ensure()
    assert virtual.state() == "ready" and len(started) == 1
    argv = started[0].args
    args = argv[argv.index(str(emulator.emulator_path())):]  # on Linux and macOS after the watchdog
    assert args[1:5] == ["-avd", "qa-phone", "-port", "5554"] and "-no-window" in args and "-wipe-data" not in args
    assert "-no-snapshot" in args  # a cold boot: no crash dialog of an earlier start comes back
    if os.name != "nt":
        assert argv[1:3] == ["-I", "-c"] and argv[3] == emulator._WATCHDOG
    assert ["-s", SERIAL, "shell", "settings", "put", "global", "window_animation_scale", "0"] in fake.calls
    assert ["-s", SERIAL, "shell", "settings", "put", "global", "hide_error_dialogs", "1"] in fake.calls
    virtual.ensure()
    assert len(started) == 1  # already on: not started again
    with kept_signals():
        virtual._stop_at_exit()  # the hub ends: its phone ends with it
    assert ["-s", SERIAL, "emu", "kill"] in fake.calls and started[0].killed
    with pytest.raises(AndroidError, match="stopping"):
        virtual.start()  # never a new phone once the hub is ending


@contextlib.contextmanager
def kept_signals() -> Iterator[None]:
    """The exit clean-up ignores Ctrl+C for the rest of the process: not for the rest of the tests."""
    import signal

    names = [name for name in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, name)]
    before = {name: signal.getsignal(getattr(signal, name)) for name in names}
    try:
        yield
    finally:
        for name, handler in before.items():
            signal.signal(getattr(signal, name), handler)


def test_the_exit_clean_up_never_sends_a_kill_to_an_emulator_that_does_not_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    fake = FakeAdb({"devices -l": OTHER_EMULATOR})  # its console says nothing
    sleep, clock = fake_time()
    virtual = Emulator(lambda: Adb(fake, exe="adb"), sleep=sleep, clock=clock)
    own = virtual._proc = FakeProcess([])
    with kept_signals():
        virtual._stop_at_exit()
    assert not any("kill" in call for call in fake.calls) and own.killed  # only QA Bot's own process is ended


def test_another_emulator_that_takes_the_port_ends_the_wait_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    fake = FakeAdb()

    def popen(args: list[str], **kw: Any) -> FakeProcess:
        fake.answers.update({"devices -l": OTHER_EMULATOR, "emu avd name": b"Pixel_8_API_34\r\nOK\r\n"})
        return FakeProcess(args, **kw)

    sleep, clock = fake_time()
    virtual = Emulator(lambda: Adb(fake, exe="adb"), run=done(0, b"accel:\n0\nWHPX is usable.\naccel"), popen=popen, sleep=sleep, clock=clock)
    with pytest.raises(AndroidError, match="Another emulator"):
        virtual.ensure()
    assert clock() < 60  # not the ten minutes of a start


def test_an_emulator_of_yours_that_boots_is_not_qa_bots_phone_starting(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    fake = FakeAdb({"devices -l": b"List of devices attached\nemulator-5554 offline\n", "emu avd name": b"Pixel_8_API_34\r\nOK\r\n"})
    virtual = Emulator(lambda: Adb(fake, exe="adb"), run=done(0, b"accel:\n0\nWHPX is usable.\naccel"))
    assert virtual.state() == "other"
    lab = AndroidLab(Adb(fake, exe="adb"), virtual=virtual)
    assert [d["serial"] for d in lab.check()["devices"]] == [SERIAL]  # still shown as yours


def test_an_emulator_that_does_not_answer_is_not_called_another_one(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    fake = FakeAdb({"devices -l": b"List of devices attached\nemulator-5554 device model:sdk\n", "getprop sys.boot_completed": b"1"})
    sleep, clock = fake_time()
    virtual = Emulator(lambda: Adb(fake, exe="adb"), run=done(0, b"accel:\n0\nWHPX is usable.\naccel"), popen=FakeProcess,
                       sleep=sleep, clock=clock)
    assert virtual.identity() is None and virtual.state() == "unknown"
    with pytest.raises(AndroidError, match="does not answer") as said:
        virtual.start()
    assert "Another emulator" not in str(said.value)
    with pytest.raises(android.DeviceError, match="does not answer"):
        AndroidLab(Adb(fake, exe="adb"), virtual=virtual).pick(SERIAL, only=True, virtual=True)
    assert [d["serial"] for d in AndroidLab(Adb(fake, exe="adb"), virtual=virtual).check()["devices"]] == []  # never "a phone of yours"
    virtual._proc = FakeProcess([])  # QA Bot's own process runs: that alone does not make the emulator on the port its own
    assert virtual.identity(fresh=True) is None
    assert virtual.state() == "starting"  # its own phone, still too busy to answer: never shown as a stranger's
    virtual.start()  # and QA Bot waits for its own start instead of giving up
    with pytest.raises(android.DeviceError, match="does not answer"):
        AndroidLab(Adb(fake, exe="adb"), virtual=virtual).pick(SERIAL, only=True, virtual=True)  # nothing installed on it yet


class PathSilent(FakeAdb):
    """The console answers its name, but the question for its folder times out."""

    def __call__(self, args: list[str], data: bytes | None, timeout: float) -> tuple[int, bytes, bytes]:
        if "path" in args:
            self.calls.append(args[1:])
            return 1, b"", b"error: the console did not answer"
        return super().__call__(args, data, timeout)


def test_a_console_error_is_no_answer_and_a_second_hub_is_not_this_one(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    listed = b"List of devices attached\nemulator-5554 device model:sdk\n"
    token = FakeAdb({"devices -l": listed, "emu avd name": b"KO: authentication token does not match ~/.emulator_console_auth_token\r\n"})
    assert Emulator(lambda: Adb(token, exe="adb")).identify() is None  # never "another emulator", so never killed for it
    mine = str(emulator.avd_folder() / "qa-phone.avd").encode()
    here = FakeAdb({"devices -l": listed, "emu avd name": b"qa-phone\r\nOK\r\n", "emu avd path": mine + b"\r\nOK\r\n"})
    assert Emulator(lambda: Adb(here, exe="adb")).identify() == "mine"
    other_hub = FakeAdb({"devices -l": listed, "emu avd name": b"qa-phone\r\nOK\r\n", "emu avd path": b"/srv/other-hub/android-avd/qa-phone.avd\r\nOK\r\n"})
    assert Emulator(lambda: Adb(other_hub, exe="adb")).identify() == "other"
    for network in (b"\\\\attacker\\share\\qa-phone.avd", b"//attacker/share/qa-phone.avd"):
        unc = FakeAdb({"devices -l": listed, "emu avd name": b"qa-phone\r\nOK\r\n", "emu avd path": network + b"\r\nOK\r\n"})
        assert Emulator(lambda unc=unc: Adb(unc, exe="adb")).identify() == "other"  # compared as text, never opened
    # The folder asked and not answered: unknown, never a yes (a second hub's busy phone is not taken for this one).
    silent = PathSilent({"devices -l": listed, "emu avd name": b"qa-phone\r\nOK\r\n"})
    assert Emulator(lambda: Adb(silent, exe="adb")).identify() is None
    # Console authentication off: adb drops the line with the name, Android tells it instead; the folder stays untold.
    no_auth = FakeAdb({"devices -l": listed, "emu avd name": b"OK\r\n", "getprop ro.boot.qemu.avd_name": b"qa-phone\n"})
    assert Emulator(lambda: Adb(no_auth, exe="adb")).identify() == "named"
    # A console error, but Android tells its own AVD name, and it is another one: surely not QA Bot's phone.
    yours = FakeAdb({"devices -l": listed, "emu avd name": b"KO: authentication token does not match\r\n",
                     "getprop ro.boot.qemu.avd_name": b"Pixel_8_API_34\n"})
    assert Emulator(lambda: Adb(yours, exe="adb")).identify() == "other"


class SlowConsole(FakeAdb):
    """An emulator whose console does not answer the first few questions (it is busy)."""

    def __init__(self, answers: dict[str, bytes], silent: int) -> None:
        super().__init__(answers)
        self.silent = silent

    def __call__(self, args: list[str], data: bytes | None, timeout: float) -> tuple[int, bytes, bytes]:
        if "emu" in args and self.silent > 0:
            self.silent -= 1
            self.calls.append(args[1:])
            return 1, b"", b"error: the console did not answer"
        return super().__call__(args, data, timeout)


def test_a_busy_emulator_of_yours_gets_a_few_tries_too(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)  # QA Bot's phone is on this computer, but off
    fake = SlowConsole({"devices -l": OTHER_EMULATOR, "emu avd name": b"Pixel_8_API_34\r\nOK\r\n"}, silent=4)
    sleep, clock = fake_time()
    lab = AndroidLab(Adb(fake, exe="adb"), virtual=Emulator(lambda: Adb(fake, exe="adb"), sleep=sleep, clock=clock))
    assert lab.pick(SERIAL, only=True).serial == SERIAL  # one slow answer never loses the run


def test_a_slow_answer_is_kept_from_when_it_came(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    sleep, clock = fake_time()
    virtual = Emulator(lambda: Adb(FakeAdb(), exe="adb"), sleep=sleep, clock=clock)

    def slow() -> str | None:
        sleep(emulator.UNKNOWN_S + 6)  # two console timeouts
        return None

    monkeypatch.setattr(virtual, "identify", slow)
    virtual._ask()
    assert virtual._seen() == (True, None)  # still valid: the next question does not start all over at once


def test_a_phone_that_tells_only_its_name_is_this_hubs_own_only_while_this_hub_runs_it(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    fake = FakeAdb({"devices -l": b"List of devices attached\nemulator-5554 device model:sdk\n", "emu avd name": b"OK\r\n",
                    "getprop ro.boot.qemu.avd_name": b"qa-phone\n", "getprop sys.boot_completed": b"1"})
    sleep, clock = fake_time()
    virtual = Emulator(lambda: Adb(fake, exe="adb"), run=done(0, b"accel:\n0\nWHPX is usable.\naccel"), popen=FakeProcess,
                       sleep=sleep, clock=clock)
    # Not started by this hub: maybe the phone of a second QA Bot on this computer. Never stopped, never tested on.
    assert virtual.state() == "unsure"
    with pytest.raises(AndroidError, match="does not tell its folder"):
        virtual.start()
    with pytest.raises(AndroidError, match="does not tell its folder"):
        virtual.stop()
    assert not any("kill" in call for call in fake.calls)
    assert "does not tell its folder" in virtual.usable()
    assert AndroidLab(Adb(fake, exe="adb"), virtual=virtual).check()["devices"] == []  # not a phone of yours either
    virtual._proc = FakeProcess([])  # started by this hub: its own phone
    assert virtual.state() == "ready" and virtual.usable() == ""


def test_a_hub_folder_on_a_network_share_is_still_its_own() -> None:
    share = r"\\server\share\qa\android-avd\qa-phone.avd"
    assert emulator._same_folder(share, Path(share)) and emulator._same_folder(share + "\\", Path(share))
    assert not emulator._same_folder(r"\\attacker\share\qa-phone.avd", Path(share))


def test_a_phone_that_an_earlier_hub_left_running_is_never_tested_on(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    fake = FakeAdb({"devices -l": b"List of devices attached\nemulator-5554 device model:sdk\n", "emu avd name": b"qa-phone\r\nOK\r\n",
                    "emu avd path": str(emulator.avd_folder() / "qa-phone.avd").encode() + b"\r\nOK\r\n",
                    "getprop sys.boot_completed": b"1"})
    sleep, clock = fake_time()
    virtual = Emulator(lambda: Adb(fake, exe="adb"), sleep=sleep, clock=clock)
    assert virtual.state() == "leftover"  # it says it is this hub's phone, but this hub did not start it
    lab = AndroidLab(Adb(fake, exe="adb"), virtual=virtual)
    assert lab.check()["devices"] == []  # not a phone of yours either
    with pytest.raises(android.DeviceError, match="earlier start"):
        lab.pick(SERIAL, only=True, virtual=True)  # nothing is installed or cleared on it


def test_a_late_answer_never_comes_back_after_a_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    virtual = Emulator(lambda: Adb(FakeAdb(), exe="adb"))

    def answer_after_a_stop() -> str:
        virtual._forget()  # the phone was stopped while the question was on its way
        return "mine"

    monkeypatch.setattr(virtual, "identify", answer_after_a_stop)
    assert virtual._ask() == "mine" and virtual._owner_seen is None  # the old answer is dropped, not remembered


def test_a_stop_asks_again_and_never_trusts_an_old_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    fake = FakeAdb({"devices -l": b"List of devices attached\nemulator-5554 device model:sdk\n", "emu avd name": b"qa-phone\r\nOK\r\n"})
    sleep, clock = fake_time()
    virtual = Emulator(lambda: Adb(fake, exe="adb"), sleep=sleep, clock=clock)
    assert virtual.identity() == "named"  # remembered for the pages
    fake.answers["emu avd name"] = b"Pixel_8_API_34\r\nOK\r\n"  # QA Bot's phone ended, an emulator of yours took the port
    with pytest.raises(AndroidError, match="not QA Bot's phone"):
        virtual.stop()
    assert not any("kill" in call for call in fake.calls)


class Silent(FakeAdb):
    """adb whose emulator console does not answer the first few times (a busy phone)."""

    def __init__(self, answers: dict[str, bytes], silent: int) -> None:
        super().__init__(answers)
        self.silent = silent

    def __call__(self, args: list[str], data: bytes | None, timeout: float) -> tuple[int, bytes, bytes]:
        if "avd" in args and self.silent > 0:
            self.silent -= 1
            self.calls.append(args[1:])
            return 1, b"", b"error: the console did not answer"
        return super().__call__(args, data, timeout)


def test_a_busy_phone_gets_a_few_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    fake = Silent({"devices -l": b"List of devices attached\nemulator-5554 device model:sdk\n", "emu avd name": b"qa-phone\r\nOK\r\n"}, silent=3)
    sleep, clock = fake_time()
    virtual = Emulator(lambda: Adb(fake, exe="adb"), sleep=sleep, clock=clock)
    virtual._proc = FakeProcess([])  # started by this hub
    lab = AndroidLab(Adb(fake, exe="adb"), virtual=virtual)
    assert lab.pick(SERIAL, only=True, virtual=True).serial == SERIAL  # not one silent moment ending the whole run


def test_a_hanging_console_does_not_hold_up_the_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    installed_phone(monkeypatch)
    monkeypatch.setattr(emulator, "PAGE_WAIT_S", 0.2)

    class Hanging(FakeAdb):
        def __call__(self, args: list[str], data: bytes | None, timeout: float) -> tuple[int, bytes, bytes]:
            if "avd" in args:
                time.sleep(1)
                raise AndroidError("The Android device did not answer within 8 seconds.")
            return super().__call__(args, data, timeout)

    fake = Hanging({"devices -l": b"List of devices attached\nemulator-5554 device model:sdk\n"})
    virtual = Emulator(lambda: Adb(fake, exe="adb"), run=done(0, b"accel:\n0\nWHPX is usable.\naccel"))
    began = time.monotonic()
    assert virtual.summary()["state"] == "unknown"
    assert time.monotonic() - began < 1


def test_a_no_of_the_hypervisor_stays_while_it_is_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    sleep, clock = fake_time()
    virtual = Emulator(lambda: Adb(FakeAdb(), exe="adb"), run=done(1, b"accel:\n1\nWHPX is not installed.\naccel"), sleep=sleep, clock=clock)
    virtual.accel()
    sleep(emulator.ACCEL_RETRY_S + 1)
    page = virtual.summary()  # asked again in the background: the page keeps the last no, never "checking"
    assert not page["accel_checking"] and not page["accel_ok"] and "WHPX" in page["accel"]
    assert virtual._accel_thread is not None
    virtual._accel_thread.join(5)


def test_the_hub_ends_like_ctrl_c_on_a_signal() -> None:
    import signal

    from qa import hub

    before = {name: signal.getsignal(getattr(signal, name)) for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)}
    try:
        for name in before:
            signal.signal(getattr(signal, name), signal.SIG_DFL)
        hub.stop_on_signals()
        for name in before:
            assert signal.getsignal(getattr(signal, name)) is hub._stop_now
        with pytest.raises(KeyboardInterrupt):
            hub._stop_now(15, None)
        for name in before:  # a second signal (a closing terminal sends two) does not cut the clean-up short
            assert signal.getsignal(getattr(signal, name)) is signal.SIG_IGN
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # started with nohup (or as a service that ignores it)
        hub.stop_on_signals()
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_IGN  # stays ignored: the hub keeps running
    finally:
        for name, handler in before.items():
            signal.signal(getattr(signal, name), handler)


def test_a_problem_in_the_background_never_leaves_the_page_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    virtual = Emulator(lambda: Adb(FakeAdb(), exe="adb"))

    def broken(*_a: Any, **_k: Any) -> None:
        raise PermissionError("android-emulator.log is in use")

    monkeypatch.setattr(virtual, "ensure", broken)
    virtual.later("start").join(5)
    assert virtual.note.startswith("Problem: PermissionError")


def test_the_note_is_the_outcome_of_the_last_click(monkeypatch: pytest.MonkeyPatch) -> None:
    # Seen on the real phone: Stop clicked while a start finished; the start's "on" came last, next to a phone that was off.
    installed_phone(monkeypatch)
    virtual = Emulator(lambda: Adb(FakeAdb(), exe="adb"))
    starting, stopping = threading.Event(), threading.Event()
    monkeypatch.setattr(virtual, "ensure", lambda: starting.wait(5))
    monkeypatch.setattr(virtual, "stop", lambda: stopping.wait(5))
    start = virtual.later("start")
    stop = virtual.later("stop")
    assert virtual.note == "Stopping the virtual phone…"  # at once, in the order of the clicks
    starting.set()
    start.join(5)
    assert virtual.note == "Stopping the virtual phone…"  # the start that ended meanwhile does not say "on"
    stopping.set()
    stop.join(5)
    assert virtual.note == "The virtual phone is off."


def test_an_arm_computer_is_told_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(emulator, "host_arch", lambda: "aarch64")
    virtual = Emulator(lambda: Adb(FakeAdb(), exe="adb"))
    with pytest.raises(AndroidError, match="x64"):
        virtual.get(fetch_list=lambda _url: pytest.fail("nothing is downloaded"))
    assert "x64" in virtual.progress.error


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
    with pytest.raises(AndroidError, match="cannot be read"):  # XML, but not the list
        find_package(b"<html><body>Sign in to the Wi-Fi</body></html>", "emulator", emulator.REPOSITORY, "linux", "x64")
    # No processor asked for (the system images): only an archive for every processor, never one for some processor.
    images = f"""<?xml version="1.0"?><sdk:sdk-sys-img xmlns:sdk="x"><remotePackage path="img">
<revision><major>1</major></revision><channelRef ref="channel-0"/><archives>
<archive><complete><size>1</size><checksum>{sha}</checksum><url>img-aarch64.zip</url></complete><host-arch>aarch64</host-arch></archive>
<archive><complete><size>2</size><checksum>{sha}</checksum><url>img.zip</url></complete></archive>
</archives></remotePackage></sdk:sdk-sys-img>""".encode()
    assert find_package(images, "img", emulator.REPOSITORY).url.endswith("/img.zip")
    with pytest.raises(AndroidError, match="no stable"):
        find_package(images.replace(b"<url>img.zip</url></complete>", b"<url>img.zip</url></complete><host-arch>x64</host-arch>"),
                     "img", emulator.REPOSITORY)


@pytest.mark.skipif(os.name == "nt", reason="the process group of the watchdog is how Linux and macOS end the phone")
def test_a_watchdog_that_has_ended_is_never_killed_by_its_number(monkeypatch: pytest.MonkeyPatch) -> None:
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: killed.append((pid, sig)))
    gone = FakeProcess([])
    gone.pid = 4242  # type: ignore[attr-defined]
    gone.kill()  # reaped: its number may belong to another program by now
    Emulator(lambda: Adb(FakeAdb(), exe="adb"))._kill_tree(gone)
    running = FakeProcess([])
    running.pid = 4243  # type: ignore[attr-defined]
    Emulator(lambda: Adb(FakeAdb(), exe="adb"))._kill_tree(running)
    assert killed == [(4243, 9)]


def test_a_failed_hypervisor_check_is_named_by_what_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    sleep, clock = fake_time()
    none_here = Emulator(lambda: Adb(FakeAdb(), exe="adb"), run=done(1, b"accel:\n1\nKVM is not installed\naccel"), sleep=sleep, clock=clock)
    none_here.accel()
    assert none_here.summary()["accel_label"] == "No hypervisor"  # never "a Windows setting" for a computer without KVM

    def timeout(*_a: Any, **_k: Any) -> Any:
        raise subprocess.TimeoutExpired("emulator", 90)

    hangs = Emulator(lambda: Adb(FakeAdb(), exe="adb"), run=timeout, sleep=sleep, clock=clock)
    hangs.accel()
    assert hangs.summary()["accel_label"] == "Emulator cannot start"
    whpx = Emulator(lambda: Adb(FakeAdb(), exe="adb"), run=done(1, b"accel:\n1\nWHPX is not enabled\naccel"), sleep=sleep, clock=clock)
    whpx.accel()
    assert whpx.summary()["accel_label"] == ("Needs a Windows setting" if os.name == "nt" else "No hypervisor")


def test_a_failed_download_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(emulator, "find_adb", lambda: "adb")
    monkeypatch.setattr(emulator, "host_arch", lambda: "x64")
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
    with pytest.raises(android.DeviceError, match="not QA Bot's phone"):  # a virtual project (or its clean-up) never takes it
        lab.pick(SERIAL, only=True, virtual=True)


def test_a_phone_of_yours_never_falls_back_to_the_virtual_phone(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    fake = FakeAdb({"devices -l": b"List of devices attached\nemulator-5554 device model:sdk\n", "emu avd name": b"qa-phone\r\nOK\r\n"})
    virtual = Emulator(lambda: Adb(fake, exe="adb"))
    virtual._proc = FakeProcess([])  # QA Bot's phone, started by this hub
    lab = AndroidLab(Adb(fake, exe="adb"), virtual=virtual)
    with pytest.raises(android.DeviceError, match="No Android device"):
        lab.pick("R5CT123", hw="R5CT123")
    # A project once made on an emulator of yours with the same adb name: never QA Bot's phone instead.
    with pytest.raises(android.DeviceError, match="not connected"):
        lab.pick(SERIAL, only=True)
    assert lab.pick(SERIAL, only=True, virtual=True).serial == SERIAL


class InstalledThere:
    """The phone on the port: it holds the app, installed at a known time."""

    def __init__(self, since: str) -> None:
        self.since = since

    def has(self, _package: str) -> bool:
        return True

    def first_install(self, _package: str) -> str:
        return self.since


def test_an_older_project_put_on_the_virtual_phone_becomes_virtual_only_by_its_install(tmp_path: Path) -> None:
    studio = Studio(tmp_path / "studio.sqlite")
    project = studio.add_project(name="Contact book", url="app:contactbook.apk", description="", devices=["phone"], may_change=True, kind="android")
    fake = FakeAdb({"devices -l": b"List of devices attached\nemulator-5554 device model:sdk\n"})
    lab = AndroidLab(Adb(fake, exe="adb"), virtual=FakeVirtual())  # type: ignore[arg-type]
    old = {"package": PACKAGE, "serial": SERIAL, "virtual": False, "ours": True, "since": "2026-11-27 10:00:00"}
    lab.phone = lambda _serial: InstalledThere("2026-11-27 10:00:00")  # type: ignore[method-assign]
    assert android.settle_legacy(lab, tmp_path, project, old)["virtual"] is True  # that copy is on QA Bot's own phone
    assert android.load_config(tmp_path, project)["virtual"] is True
    lab.phone = lambda _serial: InstalledThere("2026-11-30 08:00:01")  # type: ignore[method-assign]
    assert android.settle_legacy(lab, tmp_path, project, old)["virtual"] is False  # another install: an emulator of yours stays yours


def test_the_evidence_names_the_phone_by_the_project() -> None:
    yours = android.AndroidRunner._evidence_of(Device(SERIAL, "device", "Pixel 8"), {"virtual": False}, None, [], "")
    ours = android.AndroidRunner._evidence_of(Device(SERIAL, "device", "sdk"), {"virtual": True}, None, [], "")
    assert yours["machine"].startswith("Android device") and ours["machine"].startswith("QA Bot's virtual phone")


def test_only_the_flag_makes_a_project_virtual() -> None:
    assert not android.is_virtual({"serial": SERIAL, "ours": True})  # an older project on an emulator of yours
    assert android.is_virtual({"serial": SERIAL, "virtual": True})


def test_an_older_project_on_the_virtual_phones_name_says_how_to_go_on(tmp_path: Path) -> None:
    studio = Studio(tmp_path / "studio.sqlite")
    project = studio.add_project(name="Contact book", url="app:contactbook.apk", description="", devices=["phone"], may_change=True, kind="android")
    android.save_config(tmp_path, project, {"package": PACKAGE, "serial": SERIAL, "virtual": False, "ours": True, "since": "2026-11-27 10:00:00"})
    run = studio.run(studio.add_run(project.id, ["phone"]).id)
    # Nothing on the port: start QA Bot's phone (or the emulator of yours).
    lab = AndroidLab(Adb(FakeAdb({"devices -l": b"List of devices attached\n"}), exe="adb"), virtual=CountingVirtual())  # type: ignore[arg-type]
    runner = android.AndroidRunner(studio, tmp_path / "shots", lab=lab, folder=tmp_path)
    with pytest.raises(android.DeviceError, match="not connected.*This project was set up on emulator-5554.*start it in the Test lab"):
        runner._attempt(None, project, run, None, "phone", 0)  # type: ignore[arg-type]
    # QA Bot's phone is on, but without the copy QA Bot installed: starting it again would never help.
    on = FakeAdb({"devices -l": b"List of devices attached\nemulator-5554 device model:sdk\n"})
    lab = AndroidLab(Adb(on, exe="adb"), virtual=FakeVirtual())  # type: ignore[arg-type]
    runner = android.AndroidRunner(studio, tmp_path / "shots", lab=lab, folder=tmp_path)
    with pytest.raises(android.DeviceError, match="virtual phone is on, but the app on it is not the copy.*Read the app again") as said:
        runner._attempt(None, project, run, None, "phone", 0)  # type: ignore[arg-type]
    assert "start it in the Test lab" not in str(said.value)


class CountingVirtual:
    """A virtual phone whose console does not answer, and that counts how often it is asked."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def identity(self, *, fresh: bool = False, patient: bool = False) -> str | None:
        self.asked.append("identity" + (" fresh" if fresh else ""))
        return None

    def usable(self) -> str:
        self.asked.append("usable")
        return self.why_not(None)

    def why_not(self, who: str | None) -> str:
        return "" if who == "mine" else "The emulator on emulator-5554 does not answer, so QA Bot cannot tell whether it is its phone."


def test_a_test_on_a_phone_of_yours_never_waits_for_the_virtual_phone() -> None:
    fake = FakeAdb({"devices -l": b"List of devices attached\nemulator-5554 device model:sdk\nR5CT123 device usb:1-1 model:Nord_5\n"})
    virtual = CountingVirtual()
    lab = AndroidLab(Adb(fake, exe="adb"), virtual=virtual)  # type: ignore[arg-type]
    assert lab.pick("R5CT123", only=True, hw="R5CT123").serial == "R5CT123"
    assert virtual.asked == []  # the emulator could not be the one chosen: its console is not asked
    with pytest.raises(android.DeviceError, match="not connected"):
        lab.pick(SERIAL, only=True)  # now it could be: asked, once
    assert virtual.asked == ["identity fresh"]
    assert lab.pick().serial == "R5CT123"  # any phone: the one that may be QA Bot's is never taken for yours


def test_a_copy_on_a_virtual_phone_that_does_not_answer_is_asked_about_once() -> None:
    fake = FakeAdb({"devices -l": b"List of devices attached\nemulator-5554 device model:sdk\n"})
    virtual = CountingVirtual()
    lab = AndroidLab(Adb(fake, exe="adb"), virtual=virtual)  # type: ignore[arg-type]
    said = android.uninstall_ours(lab, {"package": PACKAGE, "serial": SERIAL, "virtual": False, "ours": True, "since": "2026-11-27 10:00:00"})
    assert len(said) == 1 and "stays on the phone emulator-5554" in said[0] and "does not answer" in said[0]
    assert virtual.asked == ["identity fresh"]  # one patient question; never a second wait
    assert not any("uninstall" in call for call in fake.calls)


class AnsweringVirtual(CountingVirtual):
    """QA Bot's own phone, on and answering; it counts how often it is asked."""

    def identity(self, *, fresh: bool = False, patient: bool = False) -> str | None:
        self.asked.append("identity" + (" fresh" if fresh else ""))
        return "mine"


def test_the_clean_up_asks_the_virtual_phone_only_when_it_is_there_and_only_once() -> None:
    legacy = {"package": PACKAGE, "serial": SERIAL, "virtual": False, "ours": True, "since": "2026-11-27 10:00:00"}
    virtual = CountingVirtual()
    nothing = AndroidLab(Adb(FakeAdb({"devices -l": b"List of devices attached\n"}), exe="adb"), virtual=virtual)  # type: ignore[arg-type]
    said = android.uninstall_ours(nothing, legacy)
    assert virtual.asked == [] and "not connected" in said[0]  # nothing on the port: no question, no wait
    own = AnsweringVirtual()
    there = AndroidLab(Adb(FakeAdb({"devices -l": b"List of devices attached\nemulator-5554 device model:sdk\n"}), exe="adb"),
                       virtual=own)  # type: ignore[arg-type]
    said = android.uninstall_ours(there, legacy)
    assert own.asked == ["identity fresh"] and "stays on the phone" in said[0]  # its answer is used, never asked again


@pytest.mark.skipif(os.name != "nt", reason="the job is how Windows ends the phone with the hub")
def test_the_job_of_the_phone_holds_it_from_its_first_moment(monkeypatch: pytest.MonkeyPatch) -> None:
    did: list[Any] = []
    lets_run = [True]
    monkeypatch.setattr(emulator.winjob, "new_job", lambda: did.append("new") or 7)
    monkeypatch.setattr(emulator.winjob, "add_process", lambda job, pid: did.append(("add", job, pid)) or True)
    monkeypatch.setattr(emulator.winjob, "resume", lambda pid: did.append(("resume", pid)) or lets_run[0])
    monkeypatch.setattr(emulator.winjob, "end_job", lambda job: did.append(("end", job)))
    virtual = Emulator(lambda: Adb(FakeAdb(), exe="adb"))
    proc = FakeProcess([])
    proc.pid = 42  # type: ignore[attr-defined]
    virtual._run_in_job(proc)
    assert did == ["new", ("add", 7, 42), ("resume", 42)] and virtual._job == 7  # in the job first, then it runs
    # Windows does not let it run: it is ended with its job, never left waiting.
    did.clear()
    lets_run[0] = False
    virtual._job = None
    with pytest.raises(AndroidError, match="did not let it run"):
        virtual._run_in_job(proc)
    assert did == ["new", ("add", 7, 42), ("resume", 42), ("end", 7)] and proc.killed and virtual._job is None


def test_the_job_of_a_start_that_ended_is_given_back(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    ended: list[int] = []
    monkeypatch.setattr(emulator.winjob, "end_job", ended.append)
    virtual = Emulator(lambda: Adb(FakeAdb(), exe="adb"), popen=FakeProcess, sleep=lambda _s: None)
    virtual._job, virtual._proc = 9, FakeProcess([])
    virtual._proc.kill()  # the phone ended while it started
    with pytest.raises(AndroidError, match="stopped while starting"):
        virtual.wait_ready()
    assert ended == [9] and virtual._job is None
    virtual._job = 11  # a job still open when the next start comes: given back first, never leaked
    virtual._launch(["emulator"])
    assert ended == [9, 11]
    virtual._proc.kill()  # nothing left for the clean-up at exit of the test run
    virtual._kill_tree(None)  # a stop in another thread already cleared the process: nothing to do, no error


def test_a_start_makes_the_folders_the_emulator_needs(monkeypatch: pytest.MonkeyPatch) -> None:
    # Found on a real computer: without "platforms" and "platform-tools" the emulator ignores ANDROID_SDK_ROOT and stops
    # with "Broken AVD system path", and without its home folder it cannot keep its files.
    installed_phone(monkeypatch)
    started: list[dict[str, Any]] = []

    def popen(argv: list[str], **kwargs: Any) -> FakeProcess:
        started.append(kwargs["env"])
        return FakeProcess([])

    virtual = Emulator(lambda: Adb(FakeAdb(), exe="adb"), popen=popen)
    virtual._launch(["emulator"])
    sdk = Path(started[0]["ANDROID_SDK_ROOT"])
    assert (sdk / "platforms").is_dir() and (sdk / "platform-tools").is_dir()
    assert Path(started[0]["ANDROID_EMULATOR_HOME"]).is_dir()
    virtual._proc.kill()


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_a_process_started_suspended_runs_once_it_is_resumed() -> None:
    from qa import winjob
    proc = subprocess.Popen([sys.executable, "-c", "print('ran')"], stdout=subprocess.PIPE, creationflags=emulator._CREATE_SUSPENDED)
    try:
        time.sleep(0.5)
        assert proc.poll() is None  # it waits
        assert winjob.resume(proc.pid)
        assert proc.communicate(timeout=30)[0].strip() == b"ran"
    finally:
        proc.kill()


def test_a_reset_that_cannot_stop_the_phone_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    fake = FakeAdb({"devices -l": b"List of devices attached\nemulator-5554 device model:sdk\n", "emu avd name": b"qa-phone\r\nOK\r\n",
                    "getprop sys.boot_completed": b"1"})
    started: list[FakeProcess] = []

    def popen(args: list[str], **kw: Any) -> FakeProcess:
        started.append(FakeProcess(args, **kw))
        return started[-1]

    sleep, clock = fake_time()
    virtual = Emulator(lambda: Adb(fake, exe="adb"), run=done(0, b"accel:\n0\nWHPX is usable.\naccel"), popen=popen, sleep=sleep, clock=clock)
    virtual._proc = FakeProcess([])
    virtual._proc.kill = lambda: None  # type: ignore[method-assign]  # a phone process that does not end
    with pytest.raises(AndroidError, match="does not stop"):
        virtual.reset()  # never "fresh again"
    assert started == []
    with pytest.raises(AndroidError, match="cannot be made fresh"):
        virtual.start(wipe=True)


def test_the_hypervisor_check_does_not_hold_up_the_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_phone(monkeypatch)
    calls: list[int] = []
    answer = threading.Event()  # the check answers only once the page has been made: never a race with the thread

    def slow(*_a: Any, **_k: Any) -> Any:
        calls.append(1)
        answer.wait(10)
        raise subprocess.TimeoutExpired("emulator", 90)

    sleep, clock = fake_time()
    virtual = Emulator(lambda: Adb(FakeAdb(), exe="adb"), run=slow, sleep=sleep, clock=clock)
    first = virtual.summary()
    answer.set()
    assert first["accel_checking"] and not first["accel_ok"]
    assert virtual._accel_thread is not None
    virtual._accel_thread.join(5)
    assert "TimeoutExpired" in virtual.summary()["accel"]
    virtual.accel()
    assert len(calls) == 1  # the no holds for a while
    sleep(emulator.ACCEL_RETRY_S + 1)  # then it is asked again, never kept for good
    virtual.accel()
    assert len(calls) == 2


class FakeVirtual:
    """The virtual phone for the hub tests: no emulator."""

    def __init__(self, installed: bool = True, accel_ok: bool = True, *, checking: bool = False, state: str = "off") -> None:
        self.ensured = 0
        self.actions: list[str] = []
        self._installed, self._accel_ok, self._checking, self._state = installed, accel_ok, checking, state

    def summary(self) -> dict[str, Any]:
        said = "QA Bot is checking whether the emulator can run on this computer…" if self._checking else \
            "WHPX is installed and usable." if self._accel_ok else "Windows Hypervisor Platform is off."
        return {"installed": self._installed, "state": self._state, "accel_ok": self._accel_ok and not self._checking,
                "accel_checking": self._checking, "accel": said,
                "accel_label": "" if self._accel_ok or self._checking else "Needs a Windows setting",
                "progress": {"step": "", "done": 0, "total": 0, "error": "", "working": False, "finished": False}, "serial": SERIAL, "note": ""}

    def ensure(self, say: Any = None) -> None:
        self.ensured += 1

    def identity(self, *, fresh: bool = False, patient: bool = False) -> str | None:
        return "mine"

    def usable(self) -> str:
        return ""

    def why_not(self, who: str | None) -> str:
        return "" if who == "mine" else "not QA Bot's phone"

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

    def pick(self, wanted: str = "", *, only: bool = False, hw: str = "", virtual: bool = False, checked: bool = False) -> Device:
        self.wanted.append((wanted, virtual))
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
    assert page is not None and b"Windows Hypervisor Platform is off" in page.body and b"Needs a Windows setting" in page.body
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
    # A page from before the update sends a bare emulator-5554: it may mean either phone, so it is asked again.
    web.uploads.mkdir(parents=True, exist_ok=True)
    sent = web.uploads / "contactbook.apk"
    sent.write_bytes(b"not read")
    again = web.post("/test/new", {"kind": "mobile", "serial": SERIAL, "_upload": str(sent), "_upload_name": "contactbook.apk"}, "c")
    assert again is not None and b"before an update" in again.body and studio.projects() == []
    for empty in ("yours:", "yours:  "):  # a phone of yours without its adb name is never saved
        again = web.post("/test/new", {"kind": "mobile", "serial": empty, "_upload": str(sent), "_upload_name": "contactbook.apk"}, "c")
        assert again is not None and b"Choose the phone again." in again.body and studio.projects() == []
    # Another emulator on the port while the hypervisor check still runs: said all the same.
    worker.android = AndroidLab(Adb(FakeAdb(), exe="adb"), virtual=FakeVirtual(checking=True, state="other"))  # type: ignore[arg-type]
    form = web.get("/test/new", {"kind": "mobile"}, "c")
    assert form is not None and b"Another emulator" in form.body
    # An emulator that has not answered yet: the Test lab looks again by itself.
    worker.android = AndroidLab(Adb(FakeAdb(), exe="adb"), virtual=FakeVirtual(state="unknown"))  # type: ignore[arg-type]
    page = web.get("/machines", {}, "c")
    assert page is not None and b"Not answering" in page.body and b'http-equiv="refresh"' in page.body
    # Another emulator on the port: the form says so before a project is made on the virtual phone.
    worker.android = AndroidLab(Adb(FakeAdb(), exe="adb"), virtual=FakeVirtual(state="other"))  # type: ignore[arg-type]
    form = web.get("/test/new", {"kind": "mobile"}, "c")
    assert form is not None and b"Another emulator" in form.body
    # While the hypervisor check runs, the virtual phone stays the first choice, before any phone of yours.
    phone = FakeAdb({"devices -l": b"List of devices attached\nR5CT123 device usb:1-1 model:Nord_5\n"})
    worker.android = AndroidLab(Adb(phone, exe="adb"), virtual=FakeVirtual(checking=True))  # type: ignore[arg-type]
    form = web.get("/test/new", {"kind": "mobile"}, "c")
    assert form is not None and form.body.index(VIRTUAL_CHOICE.encode()) < form.body.index(b"R5CT123")
    assert b'value="yours:R5CT123"' in form.body  # a phone of yours is never sent as a bare adb name
    # Another emulator on the port: the Test lab says so, never "Ready".
    worker.android = AndroidLab(Adb(FakeAdb(), exe="adb"), virtual=FakeVirtual(state="other"))  # type: ignore[arg-type]
    page = web.get("/machines", {}, "c")
    assert page is not None and b"Port in use" in page.body and b"It is off now" not in page.body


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
    for r in studio.results(run.id):  # every case in full: a run on a real phone that fails says why
        print(f"[{r.state}] {studio.case(r.case_id).title}: {r.actual}")
    assert {"Tap “Help”: Contact book stops (crash)", "“Save” with every field empty is accepted", "Buttons without a label for TalkBack"} <= titles
