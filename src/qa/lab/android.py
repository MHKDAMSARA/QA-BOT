"""Android devices for the AI QA engineer, through adb: a phone with USB (or wireless) debugging,
the Android emulator, or Android in Docker (redroid) on a Linux server.

QA Bot installs the app (.apk), clears the data of that app before each test case, opens it,
reads the screen as the UI tree of Android (uiautomator: every text, field and button with
its place), taps and types like a person, and reads the crash log of the app.

It touches only the app under test. It refuses to clear the data of an app that was on
the phone before QA Bot installed it: that would delete the data of a real app.
"""

from __future__ import annotations

import http.client
import ipaddress
import os
import re
import shutil
import struct
import subprocess
import threading
import time
import urllib.request
import uuid
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

from qa.lab.docker import LabError

Call = Callable[[list[str], bytes | None, float], tuple[int, bytes, bytes]]
PACKAGE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")  # always with fullmatch


def checked_package(name: str) -> str:
    """A package name that is safe to give to the shell of the phone: letters, digits, _ and dots only."""
    if not isinstance(name, str) or len(name) > 255 or not PACKAGE.fullmatch(name):
        raise AndroidError(f"{name!r} is not a package name of Android.")
    return name
CRASH_WORDS = re.compile(r"keeps stopping|has stopped|isn.t responding|not responding|stopped unexpectedly", re.I)


class AndroidError(LabError):
    """The Android device, or adb, cannot be used."""


TOOLS_URL = "https://dl.google.com/android/repository/platform-tools-latest-{system}.zip"
TOOLS_MAX_BYTES = 80 * 1024 * 1024
ADDRESS = re.compile(r"^(\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})$")
# A phone that adb found by itself in the network (Wireless debugging, Android 11 or newer).
MDNS_NAME = re.compile(r"^adb-[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\._adb-tls-connect\._tcp\.?$")
MAX_MANIFEST = 4 * 1024 * 1024
# Screens of Android that come over an app without ending it: a permission question, "open with".
SYSTEM_OVER = frozenset({"com.google.android.permissioncontroller", "com.android.permissioncontroller"})
_TOOLS_LOCK = threading.Lock()


def same_install(one: str, other: str) -> bool:
    """Two firstInstallTime texts of one install: Android writes them in the time zone of the phone, which can change."""
    try:
        a = time.mktime(time.strptime(one, "%Y-%m-%d %H:%M:%S"))
        b = time.mktime(time.strptime(other, "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return False
    delta = abs(a - b)
    return delta % 900 == 0 and delta <= 14 * 3600  # time zones differ by whole quarter hours, at most 14 hours


def wireless(serial: str) -> bool:
    """Is this adb name a network link (Wi-Fi, a host name, a container) rather than a USB cable?"""
    return bool(MDNS_NAME.fullmatch(serial) or re.fullmatch(r".+:\d{1,5}", serial))


def tools_folder() -> Path:
    """Where the hub keeps the platform-tools it downloaded itself."""
    from qa.paths import qa_home  # here: qa.paths is light, but this module is also used without it

    return qa_home() / "platform-tools"


def find_adb() -> str:
    """adb: on the PATH, the copy the hub downloaded, the Android SDK, or a platform-tools folder of this user.

    Never a folder that every user of the machine can write, such as C:\\platform-tools: another
    user could put an adb.exe there that the hub would then run.
    """
    found = shutil.which("adb")
    if found:
        return found
    own = tools_folder() / ("adb.exe" if os.name == "nt" else "adb")
    if own.is_file():
        return str(own)
    names = ["adb.exe", "adb"] if os.name == "nt" else ["adb"]
    homes = [os.environ.get("ANDROID_HOME", ""), os.environ.get("ANDROID_SDK_ROOT", ""),
             str(Path(os.environ["LOCALAPPDATA"]) / "Android" / "Sdk") if os.environ.get("LOCALAPPDATA") else "",
             str(Path.home() / "Android" / "Sdk")]
    folders = [Path(h) / "platform-tools" for h in homes if h] + \
        [Path.home() / "platform-tools", Path.home() / "Downloads" / "platform-tools"]
    for folder in folders:
        for name in names:
            if (folder / name).is_file():
                return str(folder / name)
    return ""


def _download(url: str, target: Path) -> None:
    """Fetch the zip of the platform-tools from Google (urllib first, then curl, which uses the trust store of Windows)."""
    try:
        with urllib.request.urlopen(url, timeout=120) as answer:  # noqa: S310 - a fixed https address of Google
            data = answer.read(TOOLS_MAX_BYTES + 1)
        if len(data) > TOOLS_MAX_BYTES:
            raise AndroidError("The download of the platform-tools is too big.")
        target.write_bytes(data)
        return
    except (OSError, http.client.HTTPException):
        pass  # for example no root certificate for Python here, or a cut connection
    curl = shutil.which("curl")
    if not curl:
        raise AndroidError("The platform-tools could not be downloaded from Google.")
    try:
        done = subprocess.run([curl, "-fsSL", "--max-time", "300", "--max-filesize", str(TOOLS_MAX_BYTES), "-o", str(target), url],  # noqa: S603
                              capture_output=True, timeout=320, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as err:
        raise AndroidError("The platform-tools could not be downloaded from Google (the download did not finish).") from err
    if done.returncode != 0:
        raise AndroidError("The platform-tools could not be downloaded from Google: " + done.stderr.decode("utf-8", "replace")[-200:])


def get_platform_tools(fetch: Callable[[str, Path], None] = _download) -> str:
    """Download the official platform-tools of Google into the folder of the hub. The path of adb.

    One download at a time (a second click is told to wait), unpacked next to the old folder and then
    swapped in as a whole.
    """
    system = "windows" if os.name == "nt" else "darwin" if os.uname().sysname == "Darwin" else "linux"  # type: ignore[attr-defined]
    folder = tools_folder()
    adb_name = "platform-tools/adb.exe" if os.name == "nt" else "platform-tools/adb"
    if not _TOOLS_LOCK.acquire(blocking=False):
        raise AndroidError("The platform-tools are being downloaded already. Wait a minute, then open this page again.")
    tag = uuid.uuid4().hex[:8]
    archive = folder.parent / f"platform-tools-{tag}.zip"
    staging = folder.parent / f"platform-tools-new-{tag}"
    old = folder.parent / f"platform-tools-old-{tag}"
    try:
        folder.parent.mkdir(parents=True, exist_ok=True)
        fetch(TOOLS_URL.format(system=system), archive)
        if not archive.is_file():
            raise AndroidError("The platform-tools were not downloaded from Google.")
        try:
            with zipfile.ZipFile(archive) as tools:
                names = [n for n in tools.namelist() if n.startswith("platform-tools/") and not n.endswith("/")]
                if adb_name not in names:
                    raise AndroidError("The download has no adb in it.")
                staging.mkdir()
                for name in names:
                    part = Path(name).relative_to("platform-tools")
                    if ".." in part.parts or part.is_absolute() or len(part.parts) > 4:
                        continue  # nothing outside the folder
                    target = staging / part
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(tools.read(name))
                    if os.name != "nt":
                        target.chmod(0o755)
        except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, ValueError) as err:
            raise AndroidError("The download of the platform-tools is not a usable zip file.") from err
        except OSError as err:
            raise AndroidError(f"The platform-tools could not be unpacked ({type(err).__name__}).") from err
        # The new folder replaces the old one as a whole, never file by file.
        try:
            if folder.exists():
                folder.rename(old)
        except OSError as err:  # for example adb.exe of the old folder is running
            raise AndroidError(f"The old platform-tools cannot be replaced ({type(err).__name__}). Stop adb and try again.") from err
        try:
            staging.rename(folder)
        except OSError as err:
            try:
                if old.exists() and not folder.exists():
                    old.rename(folder)
            except OSError:
                pass  # the old tools stay in platform-tools-old-*, never deleted while they are the only copy
            raise AndroidError(f"The platform-tools could not be put in place ({type(err).__name__}).") from err
    finally:
        archive.unlink(missing_ok=True)
        shutil.rmtree(staging, ignore_errors=True)
        if folder.exists():
            shutil.rmtree(old, ignore_errors=True)
        _TOOLS_LOCK.release()
    return str(folder / Path(adb_name).name)


def check_address(text: str) -> str:
    """An address of a phone in the private network, like 192.168.1.23:37155. An error for anything else."""
    match = ADDRESS.fullmatch(text.strip())
    if not match:
        raise AndroidError("Give the address as the phone shows it, like 192.168.1.23:37155.")
    try:
        ip = ipaddress.ip_address(match.group(1))
    except ValueError as err:
        raise AndroidError("This is not an IP address.") from err
    port = int(match.group(2))
    if not (ip.is_private and not ip.is_loopback) or not 1024 <= port <= 65535:
        raise AndroidError("Only a phone in your own network (a private address such as 192.168.x.x) can be paired.")
    return f"{ip}:{port}"


def _subprocess(args: list[str], data: bytes | None, timeout: float) -> tuple[int, bytes, bytes]:
    try:
        done = subprocess.run(args, input=data, capture_output=True, timeout=timeout, check=False,  # noqa: S603 - an argument list, no shell
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError as err:
        raise AndroidError("adb (Android platform-tools) is not installed on this machine.") from err
    except subprocess.TimeoutExpired as err:
        raise AndroidError(f"The Android device did not answer within {timeout:.0f} seconds.") from err
    except OSError as err:  # for example an app-control policy of Windows blocks adb.exe
        raise AndroidError(f"adb cannot be started on this machine ({type(err).__name__}: {err}).") from err
    return done.returncode, done.stdout, done.stderr


# --------------------------------------------------------------------------
# The package name of an APK (from its binary AndroidManifest.xml)
# --------------------------------------------------------------------------


def apk_package(path: Path) -> str:
    """The package name of an .apk, read from its binary manifest. An error when it is not an app."""
    try:
        with zipfile.ZipFile(path) as apk:
            if apk.getinfo("AndroidManifest.xml").file_size > MAX_MANIFEST:
                raise AndroidError("The manifest of this .apk is too big to be real.")
            data = apk.read("AndroidManifest.xml")
    except (zipfile.BadZipFile, KeyError, OSError, zlib.error, NotImplementedError, RuntimeError, ValueError, EOFError) as err:
        raise AndroidError("This file is not an Android app (.apk) that can be read: it has no readable AndroidManifest.xml.") from err
    try:
        name = _manifest_package(data)
    except (struct.error, IndexError, UnicodeDecodeError) as err:
        raise AndroidError("The manifest of this .apk cannot be read.") from err
    if len(name) > 255 or not PACKAGE.fullmatch(name):
        raise AndroidError("The manifest of this .apk has no valid package name.")
    return name


NO_NAMESPACE = 0xFFFFFFFF
TYPE_STRING = 0x03


def _manifest_package(data: bytes) -> str:
    """The package attribute of <manifest>, read like Android does: the first start tag must be <manifest>,
    the attribute has no namespace, and its value is its raw string or a typed string."""
    strings: list[str] = []
    offset = 8  # the header of the file
    while offset + 8 <= len(data):
        kind, header, size = struct.unpack_from("<HHI", data, offset)
        if size < 8:
            break
        if kind == 0x0001:  # the string pool
            count, _styles, flags, start, _style_start = struct.unpack_from("<IIIII", data, offset + 8)
            utf8 = bool(flags & 0x100)
            base = offset + start
            for n in range(count):
                at = base + struct.unpack_from("<I", data, offset + header + 4 * n)[0]
                if utf8:
                    at += 2 if data[at] & 0x80 else 1  # the length in characters
                    length = data[at] & 0x7F
                    if data[at] & 0x80:
                        length = (length << 8) | data[at + 1]
                        at += 1
                    strings.append(data[at + 1:at + 1 + length].decode("utf-8", "replace"))
                else:
                    length = struct.unpack_from("<H", data, at)[0]
                    if length & 0x8000:
                        length = ((length & 0x7FFF) << 16) | struct.unpack_from("<H", data, at + 2)[0]
                        at += 2
                    strings.append(data[at + 2:at + 2 + 2 * length].decode("utf-16-le", "replace"))
        elif kind == 0x0102:  # the first start tag: it must be <manifest>
            ext = offset + header  # the element comes after the header of the node, whatever its size
            _tag_ns, name, attr_start, attr_size, attr_count = struct.unpack_from("<IIHHH", data, ext)
            if strings[name] != "manifest" or attr_size < 20:
                return ""
            for n in range(attr_count):
                at = ext + attr_start + n * attr_size
                attr_ns, attr_name, raw = struct.unpack_from("<III", data, at)
                if attr_ns != NO_NAMESPACE or strings[attr_name] != "package":
                    continue  # Android takes only the package attribute without a namespace
                if raw != NO_NAMESPACE:
                    return strings[raw]
                _size, _res0, data_type, value = struct.unpack_from("<HBBI", data, at + 12)
                return strings[value] if data_type == TYPE_STRING else ""
            return ""
        offset += size
    return ""


# --------------------------------------------------------------------------
# The screen: the UI tree of Android
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Node:
    text: str
    desc: str
    rid: str
    cls: str
    package: str
    clickable: bool
    enabled: bool
    password: bool
    x: int
    y: int
    w: int
    h: int
    hint: str = ""

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.w // 2, self.y + self.h // 2

    @property
    def label(self) -> str:
        return self.text or self.desc or (self.hint if "EditText" in self.cls else "")

    @property
    def editable(self) -> bool:
        return "EditText" in self.cls


@dataclass
class Screen:
    width: int = 0
    height: int = 0
    nodes: list[Node] = field(default_factory=list)

    def of(self, package: str) -> list[Node]:
        return [n for n in self.nodes if n.package == package]

    def texts(self, package: str = "") -> list[str]:
        return [n.label for n in self.nodes if n.label and (not package or n.package == package)]

    def find(self, wanted: str, package: str = "") -> Node | None:
        """The node with this text or label: an exact match first, then one that contains it."""
        target = " ".join(wanted.lower().split())
        nodes = [n for n in self.nodes if not package or n.package == package]
        for test in (lambda label: label == target, lambda label: target in label):
            for node in nodes:
                if node.label and test(" ".join(node.label.lower().split())) and node.w > 0 and node.h > 0:
                    return node
        return None

    def field(self, wanted: str, package: str = "") -> Node | None:
        """A text field by its hint, text or id."""
        target = wanted.lower()
        for node in self.nodes:
            if node.editable and (not package or node.package == package) and \
                    (target in node.label.lower() or target in node.rid.lower().rsplit("/", 1)[-1]):
                return node
        return None


_BOUNDS = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


def parse_screen(xml: bytes, width: int = 0, height: int = 0) -> Screen:
    """The UI tree from `uiautomator dump`. It comes from the app under test, so it is read as data only."""
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError as err:
        raise AndroidError("The screen of the device cannot be read.") from err
    nodes = []
    for item in root.iter("node"):
        match = _BOUNDS.fullmatch(item.get("bounds", ""))
        if not match:
            continue
        x1, y1, x2, y2 = (int(v) for v in match.groups())
        nodes.append(Node(text=item.get("text", "")[:200], desc=item.get("content-desc", "")[:200], rid=item.get("resource-id", "")[:200],
                          cls=item.get("class", "")[:100], package=item.get("package", "")[:200], clickable=item.get("clickable") == "true",
                          enabled=item.get("enabled") != "false", password=item.get("password") == "true",
                          x=x1, y=y1, w=max(0, x2 - x1), h=max(0, y2 - y1), hint=item.get("hint", "")[:200]))
        if len(nodes) >= 2000:
            break
    return Screen(width, height, nodes)


# --------------------------------------------------------------------------
# adb and one device
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Device:
    serial: str
    state: str
    model: str


class Adb:
    def __init__(self, call: Call | None = None, exe: str | None = None) -> None:
        self._fake = call is not None
        self.exe = exe or find_adb() or "adb"
        self._call = call or _subprocess

    def found(self) -> bool:
        return self._fake or bool(shutil.which(self.exe) or Path(self.exe).is_file())

    def run(self, *args: str, serial: str = "", data: bytes | None = None, timeout: float = 60, check: bool = True) -> bytes:
        code, out, err = self._call([self.exe, *(["-s", serial] if serial else []), *args], data, timeout)
        if check and code != 0:
            said = " ".join((err or out).decode("utf-8", "replace").split())[-300:]
            raise AndroidError(said or f"adb {args[0] if args else ''} failed (exit code {code}).")
        return out

    def pair(self, address: str, code: str) -> str:
        """Pair with a phone by Wireless debugging (Android 11 or newer): its pairing address and 6-digit code."""
        if not re.fullmatch(r"\d{6}", code.strip()):
            raise AndroidError("The pairing code is the 6 digits that the phone shows.")
        out = self.run("pair", check_address(address), code.strip(), timeout=60).decode("utf-8", "replace")
        if "Successfully" not in out:
            raise AndroidError(" ".join(out.split())[-200:] or "The phone did not pair.")
        return " ".join(out.split())[-200:]

    def connect(self, address: str) -> str:
        out = self.run("connect", check_address(address), timeout=30).decode("utf-8", "replace")
        if "connected" not in out or "failed" in out or "cannot" in out:
            raise AndroidError(" ".join(out.split())[-200:] or "The phone did not connect.")
        return " ".join(out.split())[-200:]

    def disconnect(self, serial: str) -> None:
        target = serial.strip()
        if not re.fullmatch(r".+:\d{1,5}", target) or target not in {d.serial for d in self.devices()}:
            raise AndroidError("Only a phone that is connected by Wi-Fi now can be disconnected.")
        out = self.run("disconnect", target, timeout=30, check=False).decode("utf-8", "replace")
        if "disconnected" not in out.lower():
            raise AndroidError(" ".join(out.split())[-200:] or "adb did not disconnect the phone.")

    def devices(self) -> list[Device]:
        if not self.found():
            return []
        try:
            out = self.run("devices", "-l", timeout=20).decode("utf-8", "replace")
        except AndroidError:
            return []
        found = []
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2:
                model = next((p.split(":", 1)[1] for p in parts[2:] if p.startswith("model:")), "")
                found.append(Device(parts[0], parts[1], model.replace("_", " ")))
        return found


class Phone:
    """One Android device with the app under test. The methods do what a person does with a phone."""

    def __init__(self, adb: Adb, serial: str, *, sleep: Callable[[float], None] = time.sleep) -> None:
        self.adb = adb
        self.serial = serial
        self._sleep = sleep
        self._size: tuple[int, int] | None = None
        self._since = ""  # the time of the device at the last clear_log()
        self._home: set[str] | None = None

    def shell(self, *args: str, timeout: float = 60, check: bool = True) -> str:
        return self.adb.run("shell", *args, serial=self.serial, timeout=timeout, check=check).decode("utf-8", "replace")

    def info(self) -> dict[str, str]:
        get = {name: self.shell("getprop", prop, timeout=20).strip() for name, prop in
               (("model", "ro.product.model"), ("maker", "ro.product.manufacturer"), ("release", "ro.build.version.release"),
                ("sdk", "ro.build.version.sdk"))}
        width, height = self.size()
        get.update(width=str(width), height=str(height), density=str(self.density()))
        return get

    def hardware_id(self) -> str:
        """The serial number of the device itself: the same over USB and over Wi-Fi, also after a reconnect."""
        for prop in ("ro.serialno", "ro.boot.serialno"):
            value = self.shell("getprop", prop, timeout=10, check=False).strip()
            if re.fullmatch(r"[A-Za-z0-9._-]{4,64}", value) and value.lower() not in ("unknown", "0123456789abcdef") \
                    and not value.upper().startswith("EMULATOR"):  # every emulator of one version says the same
                return value
        return ""

    def size(self) -> tuple[int, int]:
        if self._size is None:
            out = self.shell("wm", "size", timeout=20)
            sizes = re.findall(r"(\d+)x(\d+)", out)
            if not sizes:
                raise AndroidError("The screen size of the device cannot be read.")
            width, height = (int(v) for v in sizes[-1])  # an override size comes last
            self._size = (width, height)
        return self._size

    def density(self) -> int:
        found = re.findall(r"(\d+)", self.shell("wm", "density", timeout=20))
        return int(found[-1]) if found else 160

    def locked(self) -> bool:
        out = self.shell("dumpsys", "window", timeout=20, check=False)
        return bool(re.search(r"(mDreamingLockscreen|isKeyguardShowing|mShowingLockscreen)=true", out))

    def wake(self) -> None:
        self.shell("input", "keyevent", "KEYCODE_WAKEUP", check=False)

    def has(self, package: str) -> bool:
        wanted = f"package:{checked_package(package)}"
        return any(line.strip() == wanted for line in self.shell("pm", "list", "packages", package, timeout=30).splitlines())

    def packages(self) -> set[str]:
        """Every package on the phone (an error when the phone does not say)."""
        out = self.shell("pm", "list", "packages", timeout=60)
        found = {line.strip().removeprefix("package:") for line in out.splitlines() if line.strip().startswith("package:")}
        if not found:
            raise AndroidError("The phone did not list its apps.")
        return found

    def install(self, apk: Path) -> None:
        self.adb.run("install", "-r", "-g", str(apk), serial=self.serial, timeout=600)

    def limit(self, package: str) -> None:
        """The app under test may not ask Android to remove other apps (one tap on OK would do it)."""
        self.shell("appops", "set", checked_package(package), "REQUEST_DELETE_PACKAGES", "deny", timeout=20, check=False)

    def first_install(self, package: str) -> str:
        """When the app was installed first: it changes when someone removes it and installs it again."""
        out = self.shell("dumpsys", "package", checked_package(package), timeout=30, check=False)
        match = re.search(r"firstInstallTime=(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", out)
        return match.group(1) if match else ""

    def focused(self) -> str:
        """The package of the activity whose window gets the next tap, or "" when that is not sure.

        Only the lines that Android writes itself count (a window title is set by the app and
        could look like one, so a line must start with mCurrentFocus= and all of them must agree).
        A window that is not an activity (the notification shade, an "isn't responding" dialog,
        a popup) is "": QA Bot does not tap when it cannot tell whose window it is.
        """
        for _ in range(3):
            out = self.shell("dumpsys", "window", timeout=30, check=False)
            values = {v.strip() for v in re.findall(r"(?m)^[ \t]*mCurrentFocus=(.*)$", out)} - {"null", ""}
            if len(values) == 1:
                match = re.fullmatch(r"Window\{[0-9a-f]+ u\d+ ([A-Za-z][\w.]*)/[\w.$]+\}", values.pop())
                return match.group(1) if match else ""
            if len(values) > 1:
                return ""  # two answers: one of them is not from Android
            self._sleep(0.3)  # between two windows
        return ""

    def uninstall(self, package: str) -> None:
        out = self.adb.run("uninstall", checked_package(package), serial=self.serial, timeout=60, check=False).decode("utf-8", "replace")
        if "Success" not in out:
            raise AndroidError(" ".join(out.split())[-200:] or "adb did not say that the app was removed.")

    def clear(self, package: str) -> None:
        self.shell("pm", "clear", checked_package(package), timeout=60)

    def stop(self, package: str) -> None:
        self.shell("am", "force-stop", checked_package(package), timeout=30, check=False)

    def launch(self, package: str) -> None:
        activity = self.shell("cmd", "package", "resolve-activity", "--brief", "-c", "android.intent.category.LAUNCHER", checked_package(package),
                              timeout=30, check=False).strip().splitlines()
        target = activity[-1].strip() if activity else ""
        if not re.fullmatch(r"[A-Za-z][\w.]*/[\w.$]+", target):  # it comes from the device: only a plain name is used
            target = ""
        if target:
            self.shell("am", "start", "-W", "-n", target, timeout=60)
        else:
            self.shell("monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1", timeout=60)

    def foreground(self) -> str:
        out = self.shell("dumpsys", "activity", "activities", timeout=20, check=False)
        match = re.search(r"(?:mResumedActivity|topResumedActivity|ResumedActivity)[^\n]*?\s([\w.]+)/", out)
        return match.group(1) if match else ""

    def alive(self, package: str) -> bool:
        return bool(self.shell("pidof", checked_package(package), timeout=20, check=False).strip())

    def has_activity(self, package: str) -> bool:
        """Does Android still keep a screen (an activity) of the app, also behind another app?"""
        out = self.shell("dumpsys", "activity", "activities", timeout=20, check=False)
        return bool(re.search(r"ActivityRecord\{[^}\n]*\s" + re.escape(checked_package(package)) + "/", out))

    def in_front(self, package: str) -> bool:
        """The app is on the screen, or a screen of Android over it (a permission question) while it runs."""
        front = self.foreground()
        return front == package or (front in SYSTEM_OVER and self.alive(package))

    def home_apps(self) -> set[str]:
        """The packages of the home screens (launchers) of the device, also when none is the default."""
        if self._home is None:
            found: set[str] = set()
            for verb in ("query-activities", "resolve-activity"):
                out = self.shell("cmd", "package", verb, "--brief", "-a", "android.intent.action.MAIN",
                                 "-c", "android.intent.category.HOME", timeout=20, check=False)
                found |= {m for m in re.findall(r"(?m)^\s*([A-Za-z][\w.]*)/", out) if m != "android"}  # not the chooser
            self._home = found
        return set(self._home)

    def clear_log(self) -> None:
        """From now on: the crash log is read from this moment (the time of the device), and emptied where Android allows."""
        stamp = self.shell("date", "+%m-%d_%H:%M:%S", timeout=20, check=False).strip()
        self._since = stamp.replace("_", " ") + ".000" if re.fullmatch(r"\d\d-\d\d_\d\d:\d\d:\d\d", stamp) else ""
        self.adb.run("logcat", "-c", serial=self.serial, timeout=20, check=False)

    def crashes(self, package: str) -> list[str]:
        """The lines of the crash log about this app (this package exactly) since the last clear_log()."""
        out = ""
        if self._since:
            try:
                out = self.adb.run("logcat", "-d", "-b", "crash", "-T", self._since, serial=self.serial, timeout=30).decode("utf-8", "replace")
            except AndroidError:
                self._since = ""  # an older logcat: the buffer was emptied by clear_log() where it could be
        if not self._since:
            out = self.adb.run("logcat", "-d", "-b", "crash", serial=self.serial, timeout=30, check=False).decode("utf-8", "replace")
        lines = out.splitlines()
        own = re.compile(r"Process: " + re.escape(package) + r"(?:[,:\s]|$)")
        hits = [n for n, line in enumerate(lines) if own.search(line)]
        found: list[str] = []
        for n in hits:
            block = [re.sub(r"^.*?AndroidRuntime:\s?", "", line) for line in lines[max(0, n - 1):n + 8]]
            found += [line for line in block if line.strip()]
        return found[:20]

    def look(self) -> Screen:
        """The screen now. A dump that fails is an error, never the screen of an earlier dump.

        uiautomator fails now and then while the screen changes (seen on a real phone right after an app crashed),
        so it gets three tries before the case is blocked."""
        dump = "/data/local/tmp/qa-bot-ui.xml"  # only the shell can write here, not the app under test
        said = ""
        for attempt in range(3):
            if attempt:
                self._sleep(1.0)
            self.shell("rm", "-f", dump, timeout=20, check=False)  # an old dump is never read as the screen now
            said = self.shell("uiautomator", "dump", dump, timeout=60, check=False)
            if "dumped to" in said:
                break
        if "dumped to" not in said:
            raise AndroidError("The screen of the device cannot be read now (uiautomator: "
                               + (" ".join(said.split())[-120:] or "no answer") + ").")
        try:
            xml = self.adb.run("exec-out", "cat", dump, serial=self.serial, timeout=30)
        finally:
            self.shell("rm", "-f", dump, timeout=20, check=False)
        width, height = self.size()
        return parse_screen(xml, width, height)

    def picture(self) -> bytes:
        try:
            data = self.adb.run("exec-out", "screencap", "-p", serial=self.serial, timeout=30)
        except AndroidError:
            return b""
        return data if data.startswith(b"\x89PNG") else b""

    def tap(self, x: int, y: int) -> None:
        self.shell("input", "tap", str(x), str(y))
        self._sleep(0.8)

    def type(self, text: str) -> None:
        # adb runs this through the shell of the device: no control characters, and every mark of
        # that shell escaped. `input text` takes no spaces, so they are sent as %s.
        text = re.sub(r"[\x00-\x1f\x7f]", "", text)
        escaped = re.sub(r"([\\\"'`$&|;<>()*~#?!\[\]{}])", r"\\\1", text[:500]).replace(" ", "%s")
        if escaped:
            self.shell("input", "text", escaped, timeout=120)
        self._sleep(0.4)

    def key(self, name: str) -> None:
        if not re.fullmatch(r"KEYCODE_[A-Z0-9_]{1,30}", name):
            raise AndroidError(f"The key {name!r} cannot be pressed.")
        self.shell("input", "keyevent", name)
        self._sleep(0.8)
