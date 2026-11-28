"""QA Bot's own Android phone: the official Android Emulator of Google with Android 14.

QA Bot gets it once from Google: the emulator (about 450 MB) and the Android 14 image with
the Google APIs (about 1.6 GB), each checked against the size and SHA-1 in Google's own list.
It makes a virtual phone of them (1080 × 2400 at 420 dpi, 2 GB of memory) and starts it
without a window. adb sees it as emulator-5554, so the tests run on it as on any phone, and
the live view shows its screen.

The emulator needs a hypervisor: on Windows the Windows Hypervisor Platform, on Linux KVM.
`Emulator.accel()` asks the emulator itself whether it can run here, and says what is missing.
"""

from __future__ import annotations

import hashlib
import http.client
import os
import re
import shutil
import stat
import subprocess
import threading
import time
import urllib.request
import uuid
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from xml.etree import ElementTree

from qa.lab.android import Adb, AndroidError, Phone, find_adb, get_platform_tools

REPOSITORY = "https://dl.google.com/android/repository/"
EMULATOR_LIST = REPOSITORY + "repository2-3.xml"
IMAGE_LIST = REPOSITORY + "sys-img/google_apis/sys-img2-3.xml"
IMAGE = "system-images;android-34;google_apis;x86_64"
LICENSE_URL = "https://developer.android.com/studio/terms"
NAME = "qa-phone"
PORT = 5554
SERIAL = f"emulator-{PORT}"
BOOT_S = 600  # the first start of a fresh phone takes a few minutes
MAX_LIST = 16 * 1024 * 1024
ARCHIVE = re.compile(r"[A-Za-z0-9._-]+\.zip")
_GET_LOCK = threading.Lock()


def _home() -> Path:
    from qa.paths import qa_home

    return qa_home()


def sdk_folder() -> Path:
    return _home() / "android-sdk"


def avd_folder() -> Path:
    return _home() / "android-avd"


def emulator_path() -> Path:
    return sdk_folder() / "emulator" / ("emulator.exe" if os.name == "nt" else "emulator")


def image_folder() -> Path:
    return sdk_folder() / "system-images" / "android-34" / "google_apis" / "x86_64"


def log_path() -> Path:
    return _home() / "android-emulator.log"


def host_os() -> str:
    return "windows" if os.name == "nt" else "macosx" if os.uname().sysname == "Darwin" else "linux"  # type: ignore[attr-defined]


# --------------------------------------------------------------------------
# Google's list of packages
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Package:
    path: str
    version: str
    url: str
    size: int
    sha1: str


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def find_package(xml: bytes, path: str, base: str, host: str = "") -> Package:
    """The stable version of a package in a list of Google (repository2-3.xml, sys-img2-3.xml)."""
    root = ElementTree.fromstring(xml)
    for item in root:
        if _local(item.tag) != "remotePackage" or item.get("path") != path:
            continue
        channel = next((c.get("ref") for c in item if _local(c.tag) == "channelRef"), "")
        if channel != "channel-0":
            continue  # only the stable one, never a preview
        revision = next((c for c in item if _local(c.tag) == "revision"), None)
        version = ".".join((e.text or "").strip() for e in revision) if revision is not None else ""
        for archive in item.iter():
            if _local(archive.tag) != "archive":
                continue
            fields = {_local(e.tag): (e.text or "").strip() for e in archive.iter()}
            if (fields.get("host-os") or "") != host:
                continue
            url = fields.get("url", "")
            if not ARCHIVE.fullmatch(url) or not fields.get("size", "").isdigit() or not re.fullmatch(r"[0-9a-f]{40}", fields.get("checksum", "")):
                raise AndroidError(f"Google's list has a strange entry for {path}.")
            return Package(path, version, base + url, int(fields["size"]), fields["checksum"])
    raise AndroidError(f"Google's list has no stable {path} for {host or 'this machine'}.")


def _fetch_list(url: str) -> bytes:
    try:
        with urllib.request.urlopen(url, timeout=60) as answer:  # noqa: S310 - a fixed https address of Google
            data = answer.read(MAX_LIST + 1)
    except (OSError, http.client.HTTPException):
        curl = shutil.which("curl")
        if not curl:
            raise AndroidError("Google's list of Android packages cannot be read from here.") from None
        try:
            done = subprocess.run([curl, "-fsSL", "--max-time", "120", url], capture_output=True, timeout=150, check=False,  # noqa: S603
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as err:
            raise AndroidError("Google's list of Android packages cannot be read from here.") from err
        if done.returncode != 0:
            raise AndroidError("Google's list of Android packages cannot be read from here.")
        data = done.stdout
    if len(data) > MAX_LIST:
        raise AndroidError("Google's list of Android packages is too big.")
    return data


# --------------------------------------------------------------------------
# Downloading and unpacking
# --------------------------------------------------------------------------


def download(package: Package, target: Path, progress: Callable[[int], None] = lambda _n: None) -> None:
    """Fetch a package to a file and check its size and SHA-1 (urllib first, then curl)."""
    try:
        done = 0
        with urllib.request.urlopen(package.url, timeout=120) as answer, target.open("wb") as out:  # noqa: S310
            while chunk := answer.read(1 << 20):
                done += len(chunk)
                if done > package.size:
                    raise AndroidError(f"The download of {package.path} is bigger than Google says.")
                out.write(chunk)
                progress(done)
    except (OSError, http.client.HTTPException):
        target.unlink(missing_ok=True)
        _curl(package, target, progress)  # for example no root certificate for Python here
    _check(package, target)


def _curl(package: Package, target: Path, progress: Callable[[int], None]) -> None:
    curl = shutil.which("curl")
    if not curl:
        raise AndroidError(f"{package.path} cannot be downloaded from Google here.")
    try:
        proc = subprocess.Popen([curl, "-fsSL", "--max-time", "7200", "--max-filesize", str(package.size), "-o", str(target), package.url],  # noqa: S603
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as err:
        raise AndroidError(f"{package.path} cannot be downloaded from Google here.") from err
    while proc.poll() is None:
        try:
            progress(target.stat().st_size)
        except OSError:
            pass
        time.sleep(1)
    if proc.returncode != 0:
        said = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", "replace")
        raise AndroidError(f"The download of {package.path} stopped: {' '.join(said.split())[-160:] or 'curl failed'}")


def _check(package: Package, target: Path) -> None:
    if target.stat().st_size != package.size:
        raise AndroidError(f"The download of {package.path} is not complete.")
    digest = hashlib.sha1()  # noqa: S324
    with target.open("rb") as data:
        while chunk := data.read(1 << 20):
            digest.update(chunk)
    if digest.hexdigest() != package.sha1:
        raise AndroidError(f"The download of {package.path} does not match the checksum of Google.")


def unpack(archive: Path, top: str, target: Path) -> None:
    """Unpack the folder `top` of a zip into `target`, as a whole: next to it first, then swapped in."""
    tag = uuid.uuid4().hex[:8]
    staging = target.parent / f".{target.name}-new-{tag}"
    old = target.parent / f".{target.name}-old-{tag}"
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(archive) as zipped:
            for info in zipped.infolist():
                name = info.filename
                if not name.startswith(top + "/") or name.endswith("/"):
                    continue
                part = PurePosixPath(name).relative_to(top)
                if ".." in part.parts or part.is_absolute() or len(part.parts) > 16:
                    continue  # nothing outside the folder
                out = staging.joinpath(*part.parts)
                out.parent.mkdir(parents=True, exist_ok=True)
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(mode) and os.name != "nt":
                    link = zipped.read(info).decode("utf-8", "replace")
                    if link.startswith("/") or ".." in PurePosixPath(link).parts:
                        continue  # a link must stay inside its folder
                    out.symlink_to(link)
                    continue
                with zipped.open(info) as source, out.open("wb") as sink:
                    shutil.copyfileobj(source, sink, 1 << 20)
                if os.name != "nt" and mode & 0o111:
                    out.chmod(0o755)
        if not staging.is_dir():
            raise AndroidError(f"The download has no {top} folder.")
        if target.exists():
            target.rename(old)
        try:
            staging.rename(target)
        except OSError:
            if old.exists() and not target.exists():
                old.rename(target)
            raise
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, ValueError, EOFError) as err:
        raise AndroidError("The download is not a usable zip file.") from err
    except OSError as err:
        raise AndroidError(f"The download could not be unpacked ({type(err).__name__}: {err}).") from err
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        if target.exists():
            shutil.rmtree(old, ignore_errors=True)


# --------------------------------------------------------------------------
# The virtual phone
# --------------------------------------------------------------------------

CONFIG = {
    "AvdId": NAME,
    "avd.ini.displayname": "QA Bot phone",
    "avd.ini.encoding": "UTF-8",
    "PlayStore.enabled": "false",
    "abi.type": "x86_64",
    "hw.cpu.arch": "x86_64",
    "hw.cpu.ncore": "2",
    "hw.ramSize": "2048",
    "vm.heapSize": "256",
    "disk.dataPartition.size": "6G",
    "hw.lcd.width": "1080",
    "hw.lcd.height": "2400",
    "hw.lcd.density": "420",
    "hw.initialOrientation": "portrait",
    "hw.keyboard": "yes",
    "hw.mainKeys": "no",
    "hw.gpu.enabled": "yes",
    "hw.gpu.mode": "swiftshader_indirect",
    "hw.audioInput": "no",
    "hw.audioOutput": "no",
    "hw.camera.back": "none",
    "hw.camera.front": "none",
    "image.sysdir.1": "system-images/android-34/google_apis/x86_64/",
    "tag.id": "google_apis",
    "tag.display": "Google APIs",
    "showDeviceFrame": "no",
}


def write_avd() -> None:
    """The virtual phone: two small text files, the way Android Studio writes them."""
    folder = avd_folder() / f"{NAME}.avd"
    folder.mkdir(parents=True, exist_ok=True)
    (avd_folder() / f"{NAME}.ini").write_text(f"avd.ini.encoding=UTF-8\npath={folder}\ntarget=android-34\n", encoding="utf-8")
    (folder / "config.ini").write_text("".join(f"{k}={v}\n" for k, v in CONFIG.items()), encoding="utf-8")


@dataclass
class Progress:
    step: str = ""
    done: int = 0
    total: int = 0
    error: str = ""
    working: bool = False
    finished: bool = False

    def state(self) -> dict[str, Any]:
        return {"step": self.step, "done": self.done, "total": self.total, "error": self.error,
                "working": self.working, "finished": self.finished}


@dataclass
class Emulator:
    """QA Bot's virtual Android phone. All of it lives in the folder of the hub."""

    adb: Callable[[], Adb]
    run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run
    popen: Callable[..., Any] = subprocess.Popen
    sleep: Callable[[float], None] = time.sleep
    progress: Progress = field(default_factory=Progress)
    note: str = ""  # what the last start, stop or reset from the page did
    _proc: Any = None
    _accel: tuple[bool, str] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # ---- set up

    def installed(self) -> bool:
        return emulator_path().is_file() and (image_folder() / "system.img").is_file() and (avd_folder() / f"{NAME}.ini").is_file()

    def get(self, fetch_list: Callable[[str], bytes] = _fetch_list,
            fetch: Callable[[Package, Path, Callable[[int], None]], None] = download) -> None:
        """Download the emulator and Android 14 from Google, unpack them and make the virtual phone."""
        if not _GET_LOCK.acquire(blocking=False):
            raise AndroidError("The virtual phone is being downloaded already.")
        p = self.progress = Progress(step="Reading the list of Google", working=True)
        try:
            if not find_adb():
                p.step = "Getting the Android platform-tools (about 8 MB)"
                get_platform_tools()
            emulator = find_package(fetch_list(EMULATOR_LIST), "emulator", REPOSITORY, host_os())
            image = find_package(fetch_list(IMAGE_LIST), IMAGE, REPOSITORY + "sys-img/google_apis/")
            sdk = sdk_folder()
            sdk.mkdir(parents=True, exist_ok=True)
            for package, top, target, title in ((emulator, "emulator", sdk / "emulator", f"the Android Emulator {emulator.version}"),
                                                (image, "x86_64", image_folder(), "Android 14 with the Google APIs")):
                if _same_version(target, package):
                    continue
                archive = sdk / f".download-{uuid.uuid4().hex[:8]}.zip"
                try:
                    p.step, p.done, p.total = f"Downloading {title} ({package.size / 1024**2:.0f} MB)", 0, package.size
                    fetch(package, archive, lambda n: setattr(p, "done", n))
                    p.step = f"Unpacking {title}"
                    unpack(archive, top, target)
                    (target / ".qa-version").write_text(f"{package.path} {package.version} {package.sha1}\n", encoding="utf-8")
                finally:
                    archive.unlink(missing_ok=True)
            write_avd()
            self._accel = None
            p.step, p.finished = "The virtual phone is ready.", True
        except AndroidError as err:
            p.error = str(err)
            raise
        except OSError as err:
            p.error = f"{type(err).__name__}: {err}"
            raise AndroidError(p.error) from err
        finally:
            p.working = False
            _GET_LOCK.release()

    def get_later(self) -> threading.Thread:
        """The same in the background: 2 GB take a while, the page shows the progress."""
        def work() -> None:
            try:
                self.get()
            except AndroidError:
                pass  # the error is in self.progress
        thread = threading.Thread(target=work, name="virtual-phone-download", daemon=True)
        thread.start()
        return thread

    # ---- can it run here?

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update(ANDROID_SDK_ROOT=str(sdk_folder()), ANDROID_HOME=str(sdk_folder()), ANDROID_AVD_HOME=str(avd_folder()),
                   ANDROID_EMULATOR_HOME=str(_home() / "android-emulator-home"))
        return env

    def accel(self, fresh: bool = False) -> tuple[bool, str]:
        """Can the emulator use a hypervisor here? (True, what it uses) or (False, what to do)."""
        if self._accel is not None and not fresh:
            return self._accel
        if not emulator_path().is_file():
            return False, "The virtual phone is not downloaded yet."
        try:
            done = self.run([str(emulator_path()), "-accel-check"], capture_output=True, timeout=90, check=False, env=self._env(),
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as err:
            self._accel = (False, f"The emulator cannot be started here ({type(err).__name__}: {err}).")
            return self._accel
        lines = [line.strip() for line in (done.stdout or b"").decode("utf-8", "replace").splitlines()]
        lines = [line for line in lines if line and line not in ("accel:", "accel")]
        if lines and lines[0].isdigit():
            lines = lines[1:]  # the number of the answer
        said = " ".join(" ".join(lines).split())
        if done.returncode == 0:
            self._accel = (True, said or "A hypervisor is ready.")
        elif os.name == "nt" and re.search(r"WHPX|Hypervisor Platform|hypervisor", said, re.I):
            self._accel = (False, "Windows Hypervisor Platform is off. Turn it on once (PowerShell as administrator: "
                                  "dism /online /enable-feature /featurename:HypervisorPlatform /all), then restart the computer. "
                                  f"The emulator says: {said[:200]}")
        else:
            self._accel = (False, f"The emulator cannot use a hypervisor here: {said[:300] or 'no answer'}")
        return self._accel

    # ---- running

    def state(self) -> str:
        """missing, off, starting or ready."""
        if not self.installed():
            return "missing"
        listed = {d.serial: d.state for d in self.adb().devices()}
        if listed.get(SERIAL) == "device":
            return "ready" if self._booted() else "starting"
        if listed.get(SERIAL) or (self._proc is not None and self._proc.poll() is None):
            return "starting"
        return "off"

    def _booted(self) -> bool:
        try:
            return Phone(self.adb(), SERIAL).shell("getprop", "sys.boot_completed", timeout=15, check=False).strip() == "1"
        except AndroidError:
            return False

    def start(self, *, wipe: bool = False) -> None:
        if not self.installed():
            raise AndroidError("QA Bot's virtual phone is not downloaded yet: get it on the Test lab page.")
        ok, said = self.accel()
        if not ok:
            raise AndroidError(said)
        if self.state() in ("ready", "starting"):
            return
        args = [str(emulator_path()), "-avd", NAME, "-port", str(PORT), "-no-window", "-no-audio", "-no-boot-anim",
                "-gpu", "swiftshader_indirect", "-accel", "on", "-no-metrics"]
        if wipe:
            args.append("-wipe-data")
        log = log_path().open("ab")
        try:
            self._proc = self.popen(args, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=self._env(),
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        except OSError as err:
            raise AndroidError(f"The emulator cannot be started here ({type(err).__name__}: {err}).") from err
        finally:
            log.close()

    def wait_ready(self, say: Callable[[str], None] = lambda _t: None, timeout: float = BOOT_S) -> None:
        deadline = time.monotonic() + timeout
        said = False
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None and SERIAL not in {d.serial for d in self.adb().devices()}:
                raise AndroidError("The virtual phone stopped while starting: " + self._log_tail())
            if self.state() == "ready":
                self._prepare()
                return
            if not said:
                say("Starting QA Bot's virtual phone (Android 14). The first start takes a few minutes.")
                said = True
            self.sleep(3)
        raise AndroidError(f"The virtual phone did not start within {timeout / 60:.0f} minutes: " + self._log_tail())

    def _prepare(self) -> None:
        """A phone for tests: no animations (pictures of a moving screen are wrong), the screen always on, unlocked."""
        phone = Phone(self.adb(), SERIAL)
        for name in ("window_animation_scale", "transition_animation_scale", "animator_duration_scale"):
            phone.shell("settings", "put", "global", name, "0", timeout=20, check=False)
        phone.shell("svc", "power", "stayon", "true", timeout=20, check=False)
        phone.shell("input", "keyevent", "KEYCODE_WAKEUP", timeout=20, check=False)
        phone.shell("wm", "dismiss-keyguard", timeout=20, check=False)

    def ensure(self, say: Callable[[str], None] = lambda _t: None) -> None:
        """The virtual phone is on and ready for a test (it is started when it is off)."""
        with self._lock:
            if self.state() == "ready":
                return
            self.start()
            self.wait_ready(say)

    def stop(self) -> None:
        with self._lock:
            self._stop()

    def _stop(self) -> None:
        self.adb().run("emu", "kill", serial=SERIAL, timeout=30, check=False)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and SERIAL in {d.serial for d in self.adb().devices()}:
            self.sleep(1)
        if self._proc is not None and self._proc.poll() is None:
            self._proc.kill()
        self._proc = None

    def reset(self, say: Callable[[str], None] = lambda _t: None) -> None:
        """A fresh phone: every app and all data gone, as on the first day."""
        with self._lock:
            self._stop()
            self.start(wipe=True)
            self.wait_ready(say)

    def later(self, action: str) -> threading.Thread:
        """start, stop or reset in the background (a start takes minutes); the page shows self.note."""
        work = {"start": (self.ensure, "The virtual phone is on."), "stop": (self.stop, "The virtual phone is off."),
                "reset": (self.reset, "The virtual phone is fresh again: every app and all data are gone.")}[action]

        def run() -> None:
            self.note = {"start": "Starting the virtual phone…", "stop": "Stopping the virtual phone…",
                         "reset": "Making the virtual phone fresh…"}[action]
            try:
                work[0]()
                self.note = work[1]
            except AndroidError as err:
                self.note = f"Problem: {err}"
        thread = threading.Thread(target=run, name=f"virtual-phone-{action}", daemon=True)
        thread.start()
        return thread

    def _log_tail(self) -> str:
        try:
            text = log_path().read_bytes()[-4000:].decode("utf-8", "replace")
        except OSError:
            return "no log"
        lines = [line.strip() for line in text.splitlines() if re.search(r"ERROR|FATAL|error|cannot|failed", line)]
        return " ".join(lines[-3:])[-300:] or " ".join(text.split())[-300:]

    def summary(self) -> dict[str, Any]:
        """What the Test lab page shows."""
        installed = self.installed()
        ok, said = self.accel() if installed else (False, "")
        return {"installed": installed, "state": self.state() if installed else "missing", "accel_ok": ok, "accel": said,
                "progress": self.progress.state(), "serial": SERIAL, "note": self.note}


def _same_version(target: Path, package: Package) -> bool:
    try:
        return (target / ".qa-version").read_text(encoding="utf-8").split()[2] == package.sha1
    except (OSError, IndexError):
        return False
