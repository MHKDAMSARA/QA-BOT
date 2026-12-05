"""Real-phone checks of QA Bot's virtual Android phone, on a desktop or laptop computer.

The tests in tests/test_emulator.py use a fake emulator. These checks start the real one (the official
Android Emulator of Google, Android 14) on this computer and do what a person and the hub do with it.
They found bugs that no fake could show: see README.md next to this file.

Run it with run.ps1 (Windows) or run.sh (Linux, WSL 2, macOS), which set up Python first.
Directly: python tests/real_phone/realcheck.py [setup|phone|kill|pages|crash|e2e|all] [--rounds N]

It uses the real folder of the hub (the same virtual phone as the hub, downloaded once, about 2 GB).
Stop the hub first: a check never touches a phone that is already running. Every check stops the phone
when it ends. Exit code: 0 every check passed, 1 a check failed, 2 this computer cannot run the phone.
"""

from __future__ import annotations

import argparse
import csv
import getpass
import os
import platform
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(REPO / "src"))  # the code of this checkout, also when the project is not installed

from qa.lab import emulator as em  # noqa: E402
from qa.lab.android import Adb, AndroidError, Phone  # noqa: E402
from qa.studio.android import AndroidLab  # noqa: E402

APK = REPO / "tests" / "android_app" / "contactbook.apk"
PACKAGE = "dev.qabot.contactbook"
# The three faults built into the test app (tests/android_app): exactly these must be found.
FAULTS = {"Tap “Help”: Contact book stops (crash)", "“Save” with every field empty is accepted", "Buttons without a label for TalkBack"}
PROCESS_NAMES = ("emulator", "qemu-system", "netsimd")  # the emulator starter, the virtual machine, its network helper


class CheckFailed(Exception):
    pass


class CannotRun(Exception):
    """This computer cannot run the virtual phone (no hypervisor, no x64 processor, no access to KVM)."""


def say(text: str) -> None:
    print(time.strftime("%H:%M:%S"), text, flush=True)


def expect(ok: object, problem: str) -> None:
    if not ok:
        raise CheckFailed(problem)


# ---- the processes of the emulator ------------------------------------------------


def emulator_processes() -> dict[int, str]:
    """The processes of emulators on this computer now, by number: the starter, qemu and netsimd."""
    found: dict[int, str] = {}
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, errors="replace", check=False).stdout
        rows = [(row[0], row[1]) for row in csv.reader(out.splitlines()) if len(row) >= 2]
    else:
        out = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "comm="], capture_output=True, text=True, errors="replace", check=False).stdout
        rows = [(os.path.basename(name.strip()), pid) for pid, _, name in (line.strip().partition(" ") for line in out.splitlines())]
    for name, pid in rows:
        if pid.strip().isdigit() and name.lower().startswith(PROCESS_NAMES):
            found[int(pid)] = name
    return found


def started_since(before: dict[int, str]) -> dict[int, str]:
    """The emulator processes that were not there before: the ones this check started (not an emulator of yours)."""
    return {pid: name for pid, name in emulator_processes().items() if before.get(pid) != name}


def still_running(ours: dict[int, str], seconds: float) -> dict[int, str]:
    """Of these processes, the ones still running after waiting up to `seconds` for them to end."""
    deadline = time.monotonic() + seconds
    while True:
        now = emulator_processes()
        left = {pid: name for pid, name in ours.items() if now.get(pid) == name}
        if not left or time.monotonic() > deadline:
            return left
        time.sleep(1)


def end_processes(processes: dict[int, str]) -> None:
    """Ends processes that a check left behind, so the computer is not left with a running emulator."""
    for pid in processes:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, check=False)
            else:
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def describe(processes: dict[int, str]) -> str:
    return ", ".join(f"{name} ({pid})" for pid, name in sorted(processes.items())) or "none"


# ---- the phone ----------------------------------------------------------------------


def phone_is_free(lab: AndroidLab) -> None:
    """A check starts only with the phone off: one that runs may be the phone of a running hub, or an emulator of yours."""
    state = lab.virtual.state()
    if state != "off":
        raise CheckFailed(f"the virtual phone is not off now (the Test lab says: {state}). Stop the hub (Ctrl+C), or the "
                          f"emulator on port {em.PORT} (adb -s {em.SERIAL} emu kill), then run this again.")


def stop_phone(lab: AndroidLab) -> None:
    try:
        lab.virtual.stop()
    except AndroidError as err:
        say(f"Stopping the phone: {err}")


def console(adb: Adb, *command: str) -> str:
    """The first line of an answer of the emulator console (through adb, as QA Bot asks it)."""
    try:
        said = adb.run("emu", *command, serial=em.SERIAL, timeout=15).decode("utf-8", "replace")
    except AndroidError as err:
        return f"(no answer: {err})"
    lines = [line.strip() for line in said.splitlines() if line.strip() and line.strip() != "OK"]
    return lines[0] if lines else ""


def wait_unlisted(adb: Adb, seconds: float) -> bool:
    """True when adb no longer lists the phone (within `seconds`)."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            listed = any(d.serial == em.SERIAL for d in adb.devices())
        except AndroidError:
            listed = True
        if not listed:
            return True
        if time.monotonic() > deadline:
            return False
        time.sleep(1)


def wait_for(test: Callable[[], bool], seconds: float, step: float = 0.5) -> bool:
    deadline = time.monotonic() + seconds
    while not test():
        if time.monotonic() > deadline:
            return False
        time.sleep(step)
    return True


# ---- the checks --------------------------------------------------------------------


def check_setup(lab: AndroidLab, _rounds: int) -> str:
    """The phone is on this computer (it is downloaded with QA Bot's own code if not), and the emulator can use a hypervisor."""
    v = lab.virtual
    if em.host_arch() != "x64":
        raise CannotRun(f"the virtual phone needs an x64 processor (Intel or AMD); this computer has {em.host_arch()}.")
    if sys.platform.startswith("linux"):
        kvm = Path("/dev/kvm")
        if not kvm.exists():
            raise CannotRun("there is no /dev/kvm, so the emulator has no hypervisor. A server or a virtual machine without "
                            "nested virtualization cannot run the phone. (WSL 2 on Windows 11 has /dev/kvm.)")
        if not os.access(kvm, os.R_OK | os.W_OK):
            raise CannotRun(f"/dev/kvm is there, but the user {getpass.getuser()} may not use it. Once: "
                            "sudo usermod -aG kvm $USER, then log in again (WSL: run 'wsl --shutdown' in Windows, then open WSL again).")
    if not v.installed():
        say("The virtual phone is not on this computer yet: downloading it from Google with QA Bot's code (about 2 GB, once).")
        thread = v.get_later()
        last = ("", -10)
        while thread.is_alive():
            p = v.progress
            percent = p.done * 100 // p.total if p.total else 0
            if p.step != last[0] or percent >= last[1] + 10:
                say(f"  {p.step} {f'{percent}%' if p.total else ''}")
                last = (p.step, percent)
            time.sleep(1)
        if v.progress.error:
            raise CheckFailed(f"the download failed: {v.progress.error}")
    expect(v.installed(), "the virtual phone is not complete after the download")
    say(f"The phone is in {em._home()}")
    ok, said = v.accel(fresh=True)
    say(f"Hypervisor check of the emulator: {said}")
    if not ok:
        raise CannotRun(f"the emulator cannot use a hypervisor here: {said}")
    return said


def check_phone(lab: AndroidLab, _rounds: int) -> str:
    """Start, then whose phone it is by its real answers, its settings for tests, then Stop: nothing of it is left."""
    v = lab.virtual
    phone_is_free(lab)
    adb = lab._adb_now()
    before = emulator_processes()
    started = time.monotonic()
    try:
        v.ensure(say)
        took = time.monotonic() - started
        say(f"Ready after {took:.0f} s.")
        ours = started_since(before)
        say(f"Its processes: {describe(ours)}")
        expect(ours, "no process of the emulator was found")
        folder = em.avd_folder() / f"{em.NAME}.avd"
        name, path = console(adb, "avd", "name"), console(adb, "avd", "path")
        prop = Phone(adb, em.SERIAL).shell("getprop", "ro.boot.qemu.avd_name", check=False).strip()
        say(f"Console 'avd name': {name!r}")
        say(f"Console 'avd path': {path!r} (the folder of this hub: {folder})")
        say(f"Android 'ro.boot.qemu.avd_name': {prop!r}")
        expect(name == em.NAME, f"the console names the phone {name!r}, not {em.NAME!r}")
        expect(em._same_folder(path, folder), "the console names another AVD folder than this hub's")
        expect(prop == em.NAME, f"Android names the phone {prop!r}, not {em.NAME!r}")
        who, state, why = v.identify(), v.state(), v.usable()
        say(f"QA Bot decides: whose = {who}, state = {state}, usable = {why or 'yes'}")
        expect(who == "mine", f"QA Bot does not take the phone for its own (it says {who!r})")
        expect(state == "ready", f"the state is {state!r}, not 'ready'")
        expect(why == "", f"QA Bot would not test on it: {why}")
        scale = Phone(adb, em.SERIAL).shell("settings", "get", "global", "animator_duration_scale", check=False).strip()
        say(f"Animations for tests: {scale!r}")
        expect(scale in ("0", "0.0"), f"the animations are not off ({scale!r}): pictures of a moving screen would be wrong")
        if os.name == "nt":
            expect(v._job is not None, "the phone is not in a Windows job, so it would outlive a hub that is killed")
            say("It runs in a Windows job that ends with the hub.")
    finally:
        stop_phone(lab)
    expect(v.state() == "off", f"after Stop the phone is {v.state()!r}, not off")
    left = still_running(ours, 30)
    if left:
        end_processes(left)
    expect(not left, f"these processes were still running after Stop: {describe(left)}")
    expect(v._job is None, "the job of the phone is still open after Stop")
    return f"ready in {took:.0f} s, whose = mine, stopped with nothing left"


def check_kill(lab: AndroidLab, _rounds: int) -> str:
    """A hub that is killed by force (Task Manager, kill -9, a crash) takes its phone with it: every process ends."""
    phone_is_free(lab)
    adb = lab._adb_now()
    before = emulator_processes()
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    hub = subprocess.Popen([sys.executable, "-u", str(Path(__file__).resolve()), "--hold"], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", env=env)
    lines: queue.Queue[str] = queue.Queue()
    threading.Thread(target=lambda: [lines.put(line) for line in hub.stdout or []], daemon=True).start()
    ours: dict[int, str] = {}
    try:
        deadline = time.monotonic() + em.BOOT_S + 60
        while True:
            try:
                line = lines.get(timeout=2)
            except queue.Empty:
                expect(hub.poll() is None, "the hub ended before its phone was ready")
                expect(time.monotonic() < deadline, "the hub did not get its phone ready in time")
                continue
            say(f"  hub: {line.rstrip()}")
            if line.startswith("HOLDING"):
                break
        ours = started_since(before)
        say(f"The phone of the hub runs: {describe(ours)}")
        expect(ours, "no process of the emulator was found")
        say(f"Killing the hub (process {hub.pid}) by force, as Task Manager, kill -9 or a crash would.")
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/PID", str(hub.pid)], capture_output=True, check=False)  # the hub alone, not its tree
        else:
            os.kill(hub.pid, signal.SIGKILL)
        hub.wait(30)
        left = still_running(ours, 30)
        expect(not left, f"these processes outlived the hub: {describe(left)}")
        expect(wait_unlisted(adb, 30), f"adb still lists {em.SERIAL} after the hub was killed")
        say("Every process of the phone ended with the hub.")
    finally:
        if hub.stdin:
            hub.stdin.close()  # a hub still holding its phone lets go of it now
        if hub.poll() is None:
            hub.kill()
        left = still_running(ours, 0)
        if left:
            say(f"Ending what was left: {describe(left)}")
            end_processes(left)
    return f"{len(ours)} processes ended with the killed hub"


def hold() -> int:
    """The "hub" of the kill check: it starts the phone and holds it until it is killed (or this check ends)."""
    lab = AndroidLab()
    lab.virtual.ensure(lambda text: print(text, flush=True))
    print("HOLDING", os.getpid(), flush=True)
    sys.stdin.read()  # until the check closes the pipe (or ends): never left running for nothing
    return 0


def check_pages(lab: AndroidLab, _rounds: int) -> str:
    """The Test lab page: Start, then Stop clicked while the start finishes. The page follows the clicks."""
    v = lab.virtual
    phone_is_free(lab)
    seen: list[tuple[str, str]] = []

    def page() -> tuple[str, str]:
        s = v.summary()
        now = (str(s["state"]), str(s["note"]))
        if not seen or seen[-1] != now:
            seen.append(now)
            say(f"  page: {now[0]:<9} {now[1]}")
        return now

    try:
        start = v.later("start")
        expect(wait_for(lambda: page()[0] == "ready" or not start.is_alive(), em.BOOT_S), "the phone did not get ready in time")
        expect(page()[0] == "ready", f"the start ended without a ready phone: {page()[1]}")
        listed = lab.check(fresh=True)
        expect(listed["virtual"]["state"] == "ready", "the Test lab does not show the phone as ready")
        expect(em.SERIAL not in [d["serial"] for d in listed["devices"]], "QA Bot's own phone is listed with the devices of yours")
        clicked = len(seen)
        stop = v.later("stop")
        say("Stop clicked (the start may still be finishing).")
        expect(wait_for(lambda: (page(), not stop.is_alive())[1], 180), "the stop did not end in time")
        start.join(30)
        final = page()
    finally:
        if v.state() != "off":
            stop_phone(lab)
    expect(final == ("off", "The virtual phone is off."), f"after Stop the page shows {final}")
    expect(not any(note == "The virtual phone is on." for _state, note in seen[clicked:]),
           "after Stop was clicked, the page said 'The virtual phone is on.'")
    return "starting -> stopping -> off, in the order of the clicks"


def check_crash(lab: AndroidLab, rounds: int) -> str:
    """The test app crashes on Help; the crash is in Android's log and the screen can be read right after it."""
    v = lab.virtual
    phone_is_free(lab)
    adb = lab._adb_now()
    reads = 0
    try:
        v.ensure(say)
        phone = Phone(adb, em.SERIAL)
        say(f"Installing the test app ({APK.relative_to(REPO).as_posix()}).")
        phone.install(APK)
        for n in range(1, rounds + 1):
            phone.stop(PACKAGE)
            phone.clear_log()
            phone.launch(PACKAGE)
            expect(wait_for(lambda: phone.in_front(PACKAGE), 30), "the test app did not open")
            time.sleep(1.5)
            node = phone.look().find("Help", PACKAGE)
            expect(node is not None, "there is no Help button on the screen of the test app")
            assert node is not None
            phone.tap(*node.center)
            crash: list[str] = []

            def crashed() -> bool:
                crash[:] = phone.crashes(PACKAGE)
                return bool(crash)

            expect(wait_for(crashed, 15, 1), "the crash of Help is not in the crash log of Android")
            expect(any("IllegalStateException" in line for line in crash), f"another crash than expected: {crash[:3]}")
            for _ in range(5):
                phone.look()  # an error here fails the check: the screen must be readable after a crash
                reads += 1
            say(f"Round {n}: the crash is in the log ({next(line for line in crash if 'IllegalStateException' in line).strip()}), "
                "5 screen reads after it worked.")
    finally:
        try:
            Phone(adb, em.SERIAL).uninstall(PACKAGE)
        except AndroidError:
            pass
        stop_phone(lab)
    return f"{rounds} crash(es) found, {reads} screen reads after them"


def check_e2e(lab: AndroidLab, rounds: int) -> str:
    """The whole way of a user: read the app, run its test cases on the phone; exactly the three faults are found."""
    from qa.studio import android
    from qa.studio.db import Studio
    from qa.studio.worker import Worker

    phone_is_free(lab)
    folder = Path(tempfile.mkdtemp(prefix="qa-real-phone-"))
    worker: Worker | None = None
    try:
        studio = Studio(folder / "studio.sqlite")
        worker = Worker(studio, folder)
        project = studio.add_project(name="Contact book", url="app:contactbook.apk", description="", devices=["phone"],
                                     may_change=True, kind="android")
        target = folder / "apps" / str(project.id) / "contactbook.apk"
        target.parent.mkdir(parents=True)
        shutil.copyfile(APK, target)
        android.save_config(folder, project, {"package": PACKAGE, "serial": em.SERIAL, "virtual": True, "ours": False})
        started = time.monotonic()
        worker._prepare(project.id)
        events = [e.text for e in studio.events(project_id=project.id)]
        expect(studio.project(project.id).state == "ready", f"the app could not be read: {events[-3:]}")
        say(f"The app was installed and read in {time.monotonic() - started:.0f} s.")
        for n in range(1, rounds + 1):
            run = studio.add_run(project.id, ["phone"])
            started = time.monotonic()
            android.AndroidRunner(studio, folder / "shots", lab=worker.android, folder=folder).run(run.id)
            results = studio.results(run.id)
            say(f"Run {n}: {len(results)} cases in {time.monotonic() - started:.0f} s.")
            for r in results:
                say(f"  [{r.state}] {studio.case(r.case_id).title}: {r.actual}")
            blocked = [r for r in results if r.state not in ("passed", "failed")]
            failed = [r for r in results if r.state == "failed"]
            expect(not blocked, f"{len(blocked)} case(s) could not run: {blocked[0].actual if blocked else ''}")
            expect(len(failed) == len(FAULTS), f"{len(failed)} cases failed in run {n}, {len(FAULTS)} expected")
        titles = {b.title for b in studio.bugs(project.id)}
        say(f"Bugs written: {sorted(titles)}")
        expect(titles == FAULTS, f"not exactly the three faults: missing {sorted(FAULTS - titles)}, extra {sorted(titles - FAULTS)}")
    finally:
        if worker is not None:
            try:
                Phone(lab._adb_now(), em.SERIAL).uninstall(PACKAGE)
            except AndroidError:
                pass
            stop_phone(worker.android)
        shutil.rmtree(folder, ignore_errors=True)
    return f"exactly the 3 faults found in {rounds} run(s)"


CHECKS: dict[str, Callable[[AndroidLab, int], str]] = {
    "setup": check_setup, "phone": check_phone, "kill": check_kill, "pages": check_pages, "crash": check_crash, "e2e": check_e2e,
}


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(errors="replace")  # a console that cannot show “ ” or … still gets the rest
    parser = argparse.ArgumentParser(description="Real-phone checks of QA Bot's virtual Android phone (see README.md).")
    parser.add_argument("checks", nargs="*", metavar="CHECK", help=f"which checks: {', '.join(CHECKS)} or all (default: all)")
    parser.add_argument("--rounds", type=int, default=1, help="how often the crash and e2e checks repeat (default 1)")
    parser.add_argument("--hold", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.hold:
        return hold()
    wanted = args.checks or ["all"]
    unknown = [c for c in wanted if c != "all" and c not in CHECKS]
    if unknown:
        parser.error(f"unknown check {unknown[0]!r}: use {', '.join(CHECKS)} or all")
    names = list(CHECKS) if "all" in wanted else ["setup", *[c for c in CHECKS if c in wanted and c != "setup"]]
    rounds = max(1, args.rounds)

    say(f"QA Bot real-phone checks on {platform.system()} {platform.release()} ({platform.machine()}), "
        f"Python {platform.python_version()}, {'WSL' if 'microsoft' in platform.release().lower() else 'no WSL'}")
    say(f"Checks: {', '.join(names)}")
    lab = AndroidLab()
    results: list[tuple[str, str, float, str]] = []
    cannot = False
    for name in names:
        if cannot:
            results.append((name, "SKIP", 0.0, "this computer cannot run the phone"))
            continue
        print(flush=True)
        say(f"==== {name}: {(CHECKS[name].__doc__ or '').strip()}")
        started = time.monotonic()
        try:
            detail = CHECKS[name](lab, rounds)
            results.append((name, "PASS", time.monotonic() - started, detail))
        except CannotRun as err:
            cannot = True
            results.append((name, "CANNOT RUN", time.monotonic() - started, str(err)))
        except (CheckFailed, AndroidError) as err:
            results.append((name, "FAIL", time.monotonic() - started, str(err)))
        except Exception as err:  # noqa: BLE001 - one broken check must not hide the others
            results.append((name, "FAIL", time.monotonic() - started, f"{type(err).__name__}: {err}"))
        except KeyboardInterrupt:
            results.append((name, "STOPPED", time.monotonic() - started, "Ctrl+C"))
            break
        say(f"{results[-1][1]} {name}: {results[-1][3]}")
    print(flush=True)
    say("==== Summary")
    for name, verdict, seconds, detail in results:
        say(f"{verdict:<10} {name:<6} {seconds:5.0f} s  {detail}")
    if cannot:
        return 2
    return 0 if all(verdict == "PASS" for _n, verdict, _s, _d in results) else 1


if __name__ == "__main__":
    sys.exit(main())
