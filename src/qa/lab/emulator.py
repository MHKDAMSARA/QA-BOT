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

import atexit
import hashlib
import http.client
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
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

from qa import winjob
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
ACCEL_RETRY_S = 120  # a "no" of the hypervisor check is asked again after this; a "yes" is kept
OWNER_S = 30  # how long the answer "whose emulator is on the port" is kept for the pages (never before a change)
UNKNOWN_S = 10  # how long "it does not answer" is kept, so a hanging console does not stall every page
PAGE_WAIT_S = 2.0  # how long a page waits for that answer
UNREADABLE = "Google's list of Android packages cannot be read (the answer is not the list; a proxy or a Wi-Fi sign-in page?)."
MAX_LIST = 16 * 1024 * 1024
ARCHIVE = re.compile(r"[A-Za-z0-9._-]+\.zip")
_GET_LOCK = threading.Lock()
_CREATE_SUSPENDED = 0x00000004  # Windows: the process waits until it is resumed (subprocess has no name for it)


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


def emulator_home() -> Path:
    return _home() / "android-emulator-home"


def make_folders() -> None:
    """The folders the emulator needs and never makes itself. It takes an SDK folder only with "platforms" and
    "platform-tools" in it (empty is enough): without them it ignores ANDROID_SDK_ROOT and stops with "Broken AVD
    system path". Its home folder must be there too, or it cannot keep its files."""
    for folder in (sdk_folder() / "platforms", sdk_folder() / "platform-tools", emulator_home()):
        folder.mkdir(parents=True, exist_ok=True)


def host_os() -> str:
    return "windows" if os.name == "nt" else "macosx" if os.uname().sysname == "Darwin" else "linux"  # type: ignore[attr-defined]


def host_arch() -> str:
    """The processor in the words of Google's list: x64 or aarch64."""
    machine = platform.machine().lower()
    return "aarch64" if machine in ("arm64", "aarch64") else "x64" if machine in ("amd64", "x86_64", "x64") else machine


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


def find_package(xml: bytes, path: str, base: str, host: str = "", arch: str = "") -> Package:
    """The stable version of a package in a list of Google (repository2-3.xml, sys-img2-3.xml):
    the full archive (never a patch) for this system and this processor."""
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError as err:
        raise AndroidError(UNREADABLE) from err
    if _local(root.tag) not in ("sdk-repository", "sdk-sys-img"):
        raise AndroidError(UNREADABLE)  # XML, but not the list: a sign-in page of a Wi-Fi or a proxy
    for item in root:
        if _local(item.tag) != "remotePackage" or item.get("path") != path:
            continue
        channel = next((c.get("ref") for c in item if _local(c.tag) == "channelRef"), "")
        if channel != "channel-0":
            continue  # only the stable one, never a preview
        revision = next((c for c in item if _local(c.tag) == "revision"), None)
        version = ".".join((e.text or "").strip() for e in revision) if revision is not None else ""
        # An archive without a processor is for every processor; one for exactly this processor goes first. When no
        # processor is asked for (the list of system images), only the archives for every processor count.
        candidates = []
        for archive in item.iter():
            if _local(archive.tag) != "archive":
                continue
            own = {_local(e.tag): (e.text or "").strip() for e in archive}  # its own fields, not those of <complete> or <patches>
            if (own.get("host-os") or "") != host:
                continue
            if (own.get("host-arch") or "") not in ("", arch):
                continue
            candidates.append((not own.get("host-arch"), archive))
        candidates.sort(key=lambda c: c[0])
        for _any_arch, archive in candidates:
            complete = next((c for c in archive if _local(c.tag) == "complete"), None)
            if complete is None:
                continue
            fields = {_local(e.tag): (e.text or "").strip() for e in complete}
            url = fields.get("url", "")
            if not ARCHIVE.fullmatch(url) or not fields.get("size", "").isdigit() or not re.fullmatch(r"[0-9a-f]{40}", fields.get("checksum", "")):
                raise AndroidError(f"Google's list has a strange entry for {path}.")
            return Package(path, version, base + url, int(fields["size"]), fields["checksum"])
    raise AndroidError(f"Google's list has no stable {path} for {' '.join(filter(None, (host, arch))) or 'this machine'}.")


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
    clock: Callable[[], float] = time.monotonic
    progress: Progress = field(default_factory=Progress)
    note: str = ""  # what the last start, stop or reset from the page did
    _proc: Any = None
    _accel: tuple[bool, str] | None = None
    _accel_label: str = ""  # what kind of "no" the last answer was, for the pages
    _accel_at: float = 0.0
    _accel_thread: threading.Thread | None = None
    _owner_seen: tuple[float, str | None] | None = None
    _owner_gen: int = 0
    _probe: threading.Thread | None = None
    _probe_lock: threading.Lock = field(default_factory=threading.Lock)
    _job: int | None = None  # Windows: the job that ends the phone with the hub
    _closing: bool = False  # the hub is ending: no new start
    _at_exit: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _accel_lock: threading.Lock = field(default_factory=threading.Lock)
    _job_lock: threading.Lock = field(default_factory=threading.Lock)
    _note_gen: int = 0  # the Start, Stop or Reset clicked last: only its outcome is the note
    _note_lock: threading.Lock = field(default_factory=threading.Lock)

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
            if host_arch() != "x64":  # the phone is an x86_64 image: an ARM computer cannot run it
                raise AndroidError(f"QA Bot's virtual phone needs an x64 computer (Intel or AMD); this one has {host_arch() or 'another processor'}. "
                                   "Connect a phone of yours instead.")
            if not find_adb():
                p.step = "Getting the Android platform-tools (about 8 MB)"
                get_platform_tools()
            emulator = find_package(fetch_list(EMULATOR_LIST), "emulator", REPOSITORY, host_os(), host_arch())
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
        except Exception as err:  # noqa: BLE001 - every problem shows on the page, in words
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
            except Exception:  # noqa: BLE001, S110 - the error is in self.progress
                pass
        thread = threading.Thread(target=work, name="virtual-phone-download", daemon=True)
        thread.start()
        return thread

    # ---- can it run here?

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update(ANDROID_SDK_ROOT=str(sdk_folder()), ANDROID_HOME=str(sdk_folder()), ANDROID_AVD_HOME=str(avd_folder()),
                   ANDROID_EMULATOR_HOME=str(emulator_home()))
        return env

    def _accel_known(self) -> tuple[bool, str] | None:
        """The last answer while it holds: a yes stays, a no is asked again after ACCEL_RETRY_S."""
        known = self._accel
        if known is not None and (known[0] or self.clock() - self._accel_at < ACCEL_RETRY_S):
            return known
        return None

    def _remember(self, answer: tuple[bool, str], label: str = "") -> tuple[bool, str]:
        self._accel, self._accel_label, self._accel_at = answer, label, self.clock()
        return answer

    def accel(self, fresh: bool = False) -> tuple[bool, str]:
        """Can the emulator use a hypervisor here? (True, what it uses) or (False, what to do)."""
        known = None if fresh else self._accel_known()
        if known is not None:
            return known
        if not emulator_path().is_file():
            return False, "The virtual phone is not downloaded yet."
        try:
            done = self.run([str(emulator_path()), "-accel-check"], capture_output=True, timeout=90, check=False, env=self._env(),
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as err:
            return self._remember((False, f"The emulator cannot be started here ({type(err).__name__}: {err})."), "Emulator cannot start")
        lines = [line.strip() for line in (done.stdout or b"").decode("utf-8", "replace").splitlines()]
        lines = [line for line in lines if line and line not in ("accel:", "accel")]
        if lines and lines[0].isdigit():
            lines = lines[1:]  # the number of the answer
        said = " ".join(" ".join(lines).split())
        if done.returncode == 0:
            return self._remember((True, said or "A hypervisor is ready."))
        if os.name == "nt" and re.search(r"WHPX|Hypervisor Platform|hypervisor", said, re.I):
            return self._remember((False, "Windows Hypervisor Platform is off. Turn it on once (PowerShell as administrator: "
                                          "dism /online /enable-feature /featurename:HypervisorPlatform /all), then restart the computer. "
                                          f"The emulator says: {said[:200]}"), "Needs a Windows setting")
        return self._remember((False, f"The emulator cannot use a hypervisor here: {said[:300] or 'no answer'}"), "No hypervisor")

    def accel_now(self) -> tuple[bool | None, str]:
        """The same without waiting, for the pages: the known answer, or (None, ...) while it is asked in the background."""
        known = self._accel_known()
        if known is not None:
            return known
        if not emulator_path().is_file():
            return False, "The virtual phone is not downloaded yet."
        with self._accel_lock:
            if self._accel_thread is None or not self._accel_thread.is_alive():
                self._accel_thread = threading.Thread(target=self.accel, kwargs={"fresh": True}, name="virtual-phone-accel-check", daemon=True)
                self._accel_thread.start()
        if self._accel is not None:
            return self._accel  # the last answer stays while it is asked again: only the very first check is "checking"
        return None, "QA Bot is checking whether the emulator can run on this computer…"

    # ---- running

    def _console(self, *command: str) -> tuple[str, str]:
        """The emulator console on SERIAL: ("answer", its first line), ("ko", an error it gave), ("empty", "")
        when it said nothing but OK, or ("none", "") when it did not answer at all (busy, gone, adb failed)."""
        try:
            said = self.adb().run("emu", *command, serial=SERIAL, timeout=8).decode("utf-8", "replace")
        except AndroidError:
            return "none", ""
        lines = [line.strip() for line in said.splitlines() if line.strip() and line.strip() != "OK"]
        if not lines:
            return "empty", ""
        if lines[0].startswith("KO"):
            return "ko", lines[0]  # for example "KO: authentication token does not match"
        return "answer", lines[0]

    def _prop_name(self) -> str:
        """The AVD name as Android itself knows it (when the console gives no text, see identify)."""
        try:
            return Phone(self.adb(), SERIAL).shell("getprop", "ro.boot.qemu.avd_name", timeout=10, check=False).strip()
        except AndroidError:
            return ""

    def identify(self) -> str | None:
        """Who is the emulator on SERIAL, by its own answers: "mine" (QA Bot's phone of this hub: its name and
        this hub's AVD folder), "named" (its name, but it does not tell its folder: QA Bot's phone of this hub,
        or of a second hub on this computer; only the emulator process this hub runs makes it this hub's own),
        "other" (an emulator of yours, or of a second hub), or None (no answer: never taken for a yes)."""
        kind, name = self._console("avd", "name")
        if kind == "none":
            kind, name = self._console("avd", "name")
        if kind != "answer":
            # No name from the console (authentication off drops the line, an error like a token that does not match,
            # or a busy console): Android tells its own AVD name. Without that either, there is no answer: an error or
            # silence is never "another emulator" and never "mine".
            name = self._prop_name()
            if not name:
                return None
        if name != NAME:
            return "other"
        kind, path = self._console("avd", "path")
        if kind == "answer":
            return "mine" if _same_folder(path, avd_folder() / f"{NAME}.avd") else "other"
        if kind in ("ko", "empty"):
            return "named"  # an emulator without "avd path" (or no console text): the name fits, the folder is not known
        return None  # the folder was asked and not answered: unknown, never a yes

    def _forget(self) -> None:
        """Whatever is on the port next is asked again; an answer still on its way is dropped."""
        self._owner_gen += 1
        self._owner_seen = None

    def _ask(self) -> str | None:
        gen = self._owner_gen
        who = self.identify()
        if gen == self._owner_gen:  # not reset meanwhile (a stop, a start, an empty port): the generation drops a late answer
            self._owner_seen = (self.clock(), who)  # held from when it came: a slow answer is not old as soon as it is kept
        return who

    def _seen(self) -> tuple[bool, str | None]:
        """(still valid, the last answer): a real answer holds OWNER_S, no answer only UNKNOWN_S."""
        seen = self._owner_seen
        if seen is None:
            return False, None
        return self.clock() - seen[0] < (OWNER_S if seen[1] is not None else UNKNOWN_S), seen[1]

    def identity(self, *, fresh: bool = False, patient: bool = False) -> str | None:
        """identify(), remembered for the pages. fresh: asked now, never a remembered answer (before anything
        that changes the phone). patient: a busy phone gets three tries."""
        if not self._running() and not self.installed():
            return "other"  # QA Bot's phone is not even on this computer
        valid, who = self._seen()
        if fresh or not valid:
            who = self._ask()
            for _try in range(2 if patient else 0):
                if who is not None:
                    break
                self.sleep(5)
                who = self._ask()
        return who

    def usable(self) -> str:
        """"" when the emulator on SERIAL is QA Bot's phone that this hub runs now (asked now); else why not.
        Both are needed: the answers alone could come from any program that listens on the port."""
        return self.why_not(self.identity(fresh=True, patient=True))

    def why_not(self, who: str | None) -> str:
        """usable() for an answer already asked for (identity(fresh=True, patient=True)): "" or why not."""
        if self._ours(who):
            return ""
        if who == "mine":
            return "QA Bot's virtual phone from an earlier start of the hub is still running. Start it again in the Test lab."
        return self._not_ours(who)

    def _ours(self, who: str | None) -> bool:
        """The emulator that answered `who` is the phone this hub runs now. A phone that tells only its name
        (not its folder) is this hub's own only while this hub's emulator process runs."""
        return who in ("mine", "named") and self._running()

    def _identity_for_page(self) -> str | None:
        """The same for the pages: asked in the background, waited for at most PAGE_WAIT_S."""
        if not self._running() and not self.installed():
            return "other"
        valid, who = self._seen()
        if valid:
            return who
        with self._probe_lock:
            if self._probe is None or not self._probe.is_alive():
                self._probe = threading.Thread(target=self._ask, name="virtual-phone-owner", daemon=True)
                self._probe.start()
            probe = self._probe
        probe.join(PAGE_WAIT_S)
        if probe.is_alive():
            return None
        return self._seen()[1]

    @staticmethod
    def _not_ours(who: str | None) -> str:
        if who == "other":
            return (f"Another emulator (not QA Bot's phone) uses {SERIAL}. QA Bot does not touch it: stop it, "
                    "or start it on another port, then try again.")
        if who == "named":
            return (f"An emulator named {NAME} that this hub did not start uses {SERIAL}, and it does not tell its folder, so QA Bot "
                    "cannot tell whether it is its own phone or the phone of a second QA Bot on this computer. QA Bot does not touch it: "
                    f"stop it (adb -s {SERIAL} emu kill), then try again.")
        return f"The emulator on {SERIAL} does not answer, so QA Bot cannot tell whether it is its phone. Try again in a minute."

    def _listed(self) -> str:
        """The adb state of SERIAL ("" when adb does not list it)."""
        return {d.serial: d.state for d in self.adb().devices()}.get(SERIAL, "")

    def _running(self) -> bool:
        proc = self._proc  # read once: a stop in another thread may set it to None meanwhile
        return proc is not None and proc.poll() is None

    def state(self, *, page: bool = False) -> str:
        """missing, off, starting, ready; other (another emulator is on the port of QA Bot's phone), unknown
        (an emulator is there and does not say whose it is), leftover (QA Bot's phone of this hub that a
        hub before this one left running: it can be stopped, but nothing is tested on it), or unsure (an
        emulator with the name of QA Bot's phone that this hub did not start and that does not tell its
        folder: maybe a second hub's phone, so it is never stopped or tested on)."""
        if not self.installed():
            return "missing"
        listed = self._listed()
        if not listed:
            self._forget()  # nothing on the port: whatever comes there next is asked again
            return "starting" if self._running() else "off"
        # Also while it boots (offline): an emulator of yours is never "QA Bot's phone starting".
        who = self._identity_for_page() if page else self.identity()
        if who == "other":
            return "other"
        if who is None:
            return "starting" if self._running() else "unknown"  # QA Bot's own phone, still too busy to answer
        if not self._running():
            return "leftover" if who == "mine" else "unsure"
        if listed == "device":
            return "ready" if self._booted() else "starting"
        return "starting"

    def _booted(self) -> bool:
        try:
            return Phone(self.adb(), SERIAL).shell("getprop", "sys.boot_completed", timeout=15, check=False).strip() == "1"
        except AndroidError:
            return False

    def start(self, *, wipe: bool = False) -> None:
        if self._closing:
            raise AndroidError("The hub is stopping: the virtual phone is not started now.")
        if not self.installed():
            raise AndroidError("QA Bot's virtual phone is not downloaded yet: get it on the Test lab page.")
        ok, said = self.accel()
        if not ok:
            raise AndroidError(said)
        now = self.state()
        if now == "unknown":  # a busy phone gets a few tries before QA Bot gives up
            self.identity(fresh=True, patient=True)
            now = self.state()
        if now == "other" and self._running():  # QA Bot's own start lost the port: wait_ready ends it
            return
        if now in ("other", "unknown", "unsure"):  # never stopped for a start: it may not be this hub's phone
            raise AndroidError(self._not_ours({"other": "other", "unsure": "named"}.get(now)))
        if now == "leftover":  # this hub's phone (by its folder) from an earlier hub: stopped, then started as QA Bot's own
            self._stop()
            now = "off"
        if now in ("ready", "starting"):
            if wipe:
                raise AndroidError("The virtual phone is still running, so it cannot be made fresh. Stop it, then try again.")
            return
        # -no-snapshot: every start is a cold boot. The quick boot of the emulator saves the whole phone at a stop and
        # brings it back at the next start, also a crash dialog of the last app it tested, which then covers every app.
        args = [str(emulator_path()), "-avd", NAME, "-port", str(PORT), "-no-window", "-no-audio", "-no-boot-anim",
                "-no-snapshot", "-gpu", "swiftshader_indirect", "-accel", "on", "-no-metrics"]
        if wipe:
            args.append("-wipe-data")
        self._launch(args)

    def _launch(self, args: list[str]) -> None:
        """Start the emulator so that it ends whenever the hub ends, also when the hub is killed or crashes:
        on Windows in a job that ends with the hub, elsewhere under a watchdog that ends it when the hub is gone."""
        try:
            make_folders()  # also for a phone downloaded before they were made
            log = log_path().open("wb")  # only the log of this start, so it does not grow from start to start
        except OSError as err:
            raise AndroidError(f"The folders or the log of the emulator cannot be written ({type(err).__name__}: {err}).") from err
        if os.name == "nt":
            # Started suspended: it is put in the job before it runs, so qemu and every other process it starts are in the job.
            argv, extra = args, {"stdin": subprocess.DEVNULL,
                                 "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                                 | _CREATE_SUSPENDED}
        else:
            # The watchdog reads the pipe from the hub: it ends when the hub's end of it closes, for whatever reason.
            argv, extra = [sys.executable, "-I", "-c", _WATCHDOG, *args], {"stdin": subprocess.PIPE, "start_new_session": True}
        self._end_job()  # the job of an earlier start (whatever of it still runs is not on the port): never left open
        try:
            if self._closing:
                raise AndroidError("The hub is stopping: the virtual phone is not started now.")
            self._proc = self.popen(argv, stdout=log, stderr=subprocess.STDOUT, env=self._env(), **extra)
        except OSError as err:
            raise AndroidError(f"The emulator cannot be started here ({type(err).__name__}: {err}).") from err
        finally:
            log.close()
        if os.name == "nt":
            self._run_in_job(self._proc)
        self._forget()
        if not self._at_exit:
            atexit.register(self._stop_at_exit)  # a clean stop first; the job or the watchdog is the safety net
            self._at_exit = True

    def _run_in_job(self, proc: Any) -> None:
        """Windows: the emulator starter, started suspended, goes into a job that ends with the hub, and only then runs.
        So every process it starts (qemu) is in the job from its first moment, and ends with the hub too."""
        pid = getattr(proc, "pid", None)
        if not pid:
            return
        job = winjob.new_job()
        if job is not None and not winjob.add_process(job, pid):
            winjob.end_job(job)
            job = None  # then Stop and the clean-up at exit end the process tree with taskkill /T
        with self._job_lock:
            self._job = job
        if not winjob.resume(pid):
            self._kill_tree(proc)  # never left waiting (and holding the files of the phone)
            raise AndroidError("The emulator cannot be started here: Windows did not let it run after it was started.")

    def wait_ready(self, say: Callable[[str], None] = lambda _t: None, timeout: float = BOOT_S) -> None:
        deadline = self.clock() + timeout
        said = False
        while self.clock() < deadline:
            if not self._running():  # QA Bot's own start has ended (whatever adb still lists for a moment)
                self._end_job()  # whatever of it is left ends now, and the job is given back
                raise AndroidError("The virtual phone stopped while starting: " + self._log_tail())
            now = self.state()
            if now == "ready" and self._ours(self.identity(fresh=True)):  # asked again right before its settings change
                self._prepare()
                return
            if now == "other" and self.identity(fresh=True) == "other":  # confirmed now, not a late old answer
                if self._running():  # another emulator holds the port: QA Bot's phone cannot come up there
                    self._kill_tree(self._proc)
                self._end_job()
                raise AndroidError(self._not_ours("other"))
            if not said:
                say("Starting QA Bot's virtual phone (Android 14). The first start takes a few minutes.")
                said = True
            self.sleep(3)
        raise AndroidError(f"The virtual phone did not start within {timeout / 60:.0f} minutes: " + self._log_tail())

    def _prepare(self) -> None:
        """A phone for tests: no animations (pictures of a moving screen are wrong), the screen always on, unlocked,
        and no "keeps stopping" or "isn't responding" dialog of Android. Such a dialog stays over the app, also when the
        app is stopped and opened again, so every later case would be blocked; a crash is read from Android's crash log."""
        phone = Phone(self.adb(), SERIAL)
        for name in ("window_animation_scale", "transition_animation_scale", "animator_duration_scale"):
            phone.shell("settings", "put", "global", name, "0", timeout=20, check=False)
        phone.shell("settings", "put", "global", "hide_error_dialogs", "1", timeout=20, check=False)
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
        """Stop QA Bot's phone and only it; an error when it is still running afterwards."""
        listed = bool(self._listed())
        who = self.identity(fresh=True, patient=True) if listed else None  # never a remembered answer before a kill
        # This hub's phone is in the list: by its folder (also one an earlier hub left running), or by its name
        # while this hub runs it. A phone that tells only its name and that this hub did not start is never stopped.
        mine = listed and (who == "mine" or self._ours(who))
        if mine:
            self.adb().run("emu", "kill", serial=SERIAL, timeout=30, check=False)
            self._wait_gone(60, listed=True)
        elif listed and not self._running():
            raise AndroidError(self._not_ours(who))
        if self._running():  # also when another emulator holds the port: only QA Bot's own process is ended
            self._kill_tree(self._proc)
            self._wait_gone(20, listed=mine)
        if self._running():
            raise AndroidError("The virtual phone does not stop: its process is still running.")
        self._proc = None
        self._end_job()
        self._forget()
        if mine and self._listed():
            raise AndroidError("The virtual phone does not stop: adb still lists it. Try again in a minute.")

    def _wait_gone(self, seconds: float, *, listed: bool) -> None:
        deadline = self.clock() + seconds
        while self.clock() < deadline and ((listed and self._listed()) or self._running()):
            self.sleep(1)

    def _stop_at_exit(self) -> None:
        """The hub ends: the phone it started ends with it. A clean stop when the phone surely is QA Bot's own,
        then its process tree in any case; no new start after this, and a second Ctrl+C does not cut it short."""
        self._closing = True
        _ignore_stop_signals()
        got = self._lock.acquire(timeout=5)  # a start that is just launching sets its process first
        try:
            proc = self._proc  # read once: a stop still running in another thread (no lock got) may clear it

            def running() -> bool:
                return proc is not None and proc.poll() is None
            if not running():
                return
            try:
                print("Stopping QA Bot's virtual phone…", file=sys.stderr)
            except (OSError, ValueError):
                pass
            try:
                # This hub runs the phone: only its own answer gets "emu kill", never another emulator's.
                if self.identify() in ("mine", "named"):
                    self.adb().run("emu", "kill", serial=SERIAL, timeout=10, check=False)
                    deadline = self.clock() + 15
                    while running() and self.clock() < deadline:
                        self.sleep(0.5)
            except Exception:  # noqa: BLE001, S110 - the process tree below ends it anyway
                pass
            finally:
                if running():
                    self._kill_tree(proc)
                self._end_job()
        finally:
            if got:
                self._lock.release()

    def _kill_tree(self, proc: Any) -> None:
        """The emulator starter and its children (qemu): on Windows they outlive a kill of the starter alone."""
        if proc is None:
            return
        pid = getattr(proc, "pid", None)
        try:
            if os.name == "nt" and self._end_job():
                pass  # every process of the phone, also the ones the starter started
            elif os.name == "nt" and pid:
                self.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30, check=False,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            elif pid and proc.poll() is None:
                # The watchdog leads its own session, so the group is the watchdog and the phone. Only while the watchdog
                # was not reaped yet: then its number is still its own, never a group of another program that got it since.
                os.killpg(pid, 9)
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            proc.kill()
        except OSError:
            pass

    def _end_job(self) -> bool:
        """End the job of the phone (and so every process in it), once: also when a stop and the clean-up at exit
        both get here. True when there was a job."""
        with self._job_lock:
            job, self._job = self._job, None
        if job is None:
            return False
        winjob.end_job(job)
        return True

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

        with self._note_lock:
            self._note_gen += 1
            gen = self._note_gen
            self.note = {"start": "Starting the virtual phone…", "stop": "Stopping the virtual phone…",
                         "reset": "Making the virtual phone fresh…"}[action]

        def say(text: str) -> None:
            # Seen on the real phone: Stop clicked while a start finished, and the start's "The virtual phone is on."
            # came last, next to a phone that was off. A newer click's note stays until that click is done.
            with self._note_lock:
                if gen == self._note_gen:
                    self.note = text

        def run() -> None:
            try:
                work[0]()
                say(work[1])
            except AndroidError as err:
                say(f"Problem: {err}")
            except Exception as err:  # noqa: BLE001 - never a note that says "…" for good
                say(f"Problem: {type(err).__name__}: {err}")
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
        ok, said = self.accel_now() if installed else (False, "")
        return {"installed": installed, "state": self.state(page=True) if installed else "missing", "accel_ok": ok is True,
                "accel_checking": ok is None, "accel": said, "accel_label": (self._accel_label or "No hypervisor") if ok is False else "",
                "progress": self.progress.state(), "serial": SERIAL, "note": self.note}


def _same_folder(said: str, folder: Path) -> bool:
    """Is the AVD folder the emulator names this hub's own? (A second hub on this computer has another one.)

    Text only: the answer comes from whatever listens on the port, so it is never opened or resolved
    (on Windows that would follow a network path like \\\\host\\share and send the user's credentials there).
    A hub folder on a network share is a network path itself, and matches as text like any other."""
    def norm(path: str) -> str:
        return os.path.normcase(os.path.normpath(path.strip().rstrip("/\\")))
    return norm(said) == norm(str(folder))


def _ignore_stop_signals() -> None:
    """While the hub cleans up at exit, a second Ctrl+C or SIGTERM does not cut the clean-up short."""
    if threading.current_thread() is not threading.main_thread():
        return
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is not None:
            try:
                signal.signal(number, signal.SIG_IGN)
            except (OSError, ValueError):
                pass


# The watchdog of the emulator on Linux and macOS (run as python -I -c, the emulator command after it). It leads its
# own session, so the hub's Ctrl+C does not stop the phone in the middle of a test step; and it ends the phone as soon
# as the hub's end of its stdin closes, which happens however the hub ends (also kill -9 or a crash).
_WATCHDOG = r"""
import os, signal, subprocess, sys, threading
child = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL)
def lifeline():
    try:
        sys.stdin.buffer.read()
    except Exception:
        pass
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(15)
        except subprocess.TimeoutExpired:
            pass
        os.killpg(0, signal.SIGKILL)
threading.Thread(target=lifeline, daemon=True).start()
code = child.wait()
os._exit(code if code >= 0 else 128 - code)  # not sys.exit: the thread above still reads stdin, which would stall the exit
"""


def _same_version(target: Path, package: Package) -> bool:
    try:
        return (target / ".qa-version").read_text(encoding="utf-8").split()[2] == package.sha1
    except (OSError, IndexError):
        return False
