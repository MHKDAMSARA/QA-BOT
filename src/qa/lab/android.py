"""Android devices for the AI QA engineer, through adb: a phone with USB (or wireless) debugging,
the Android emulator, or Android in Docker (redroid) on a Linux server.

QA Bot installs the app (.apk), clears the data of that app before each test case, opens it,
reads the screen as the UI tree of Android (uiautomator: every text, field and button with
its place), taps and types like a person, and reads the crash log of the app.

It touches only the app under test. It refuses to clear the data of an app that was on
the phone before QA Bot installed it: that would delete the data of a real app.
"""

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import struct
import subprocess
import time
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

from qa.lab.docker import LabError

Call = Callable[[list[str], bytes | None, float], tuple[int, bytes, bytes]]
PACKAGE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")
CRASH_WORDS = re.compile(r"keeps stopping|has stopped|isn.t responding|not responding|stopped unexpectedly", re.I)


class AndroidError(LabError):
    """The Android device, or adb, cannot be used."""


TOOLS_URL = "https://dl.google.com/android/repository/platform-tools-latest-{system}.zip"
TOOLS_MAX_BYTES = 80 * 1024 * 1024
ADDRESS = re.compile(r"^(\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})$")


def tools_folder() -> Path:
    """Where the hub keeps the platform-tools it downloaded itself."""
    from qa.paths import qa_home  # here: qa.paths is light, but this module is also used without it

    return qa_home() / "platform-tools"


def find_adb() -> str:
    """adb: on the PATH, the copy the hub downloaded, the Android SDK, or a platform-tools folder in a usual place."""
    found = shutil.which("adb")
    if found:
        return found
    own = tools_folder() / ("adb.exe" if os.name == "nt" else "adb")
    if own.is_file():
        return str(own)
    names = ["adb.exe", "adb"] if os.name == "nt" else ["adb"]
    homes = [os.environ.get("ANDROID_HOME", ""), os.environ.get("ANDROID_SDK_ROOT", ""),
             str(Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk"), str(Path.home() / "Android" / "Sdk"), ""]
    folders = [Path(h) / "platform-tools" for h in homes if h] + \
        [Path.home() / "platform-tools", Path.home() / "Downloads" / "platform-tools", Path("C:/platform-tools"), Path("C:/Android/platform-tools")]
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
    except OSError:
        pass  # for example no root certificate for Python here
    curl = shutil.which("curl")
    if not curl:
        raise AndroidError("The platform-tools could not be downloaded from Google.")
    done = subprocess.run([curl, "-fsSL", "--max-time", "300", "--max-filesize", str(TOOLS_MAX_BYTES), "-o", str(target), url],  # noqa: S603
                          capture_output=True, timeout=320, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if done.returncode != 0:
        raise AndroidError("The platform-tools could not be downloaded from Google: " + done.stderr.decode("utf-8", "replace")[-200:])


def get_platform_tools(fetch: Callable[[str, Path], None] = _download) -> str:
    """Download the official platform-tools of Google into the folder of the hub. The path of adb."""
    system = "windows" if os.name == "nt" else "darwin" if os.uname().sysname == "Darwin" else "linux"  # type: ignore[attr-defined]
    folder = tools_folder()
    folder.parent.mkdir(parents=True, exist_ok=True)
    archive = folder.parent / "platform-tools.zip"
    fetch(TOOLS_URL.format(system=system), archive)
    try:
        with zipfile.ZipFile(archive) as tools:
            names = [n for n in tools.namelist() if n.startswith("platform-tools/") and not n.endswith("/")]
            adb_name = "platform-tools/adb.exe" if os.name == "nt" else "platform-tools/adb"
            if adb_name not in names:
                raise AndroidError("The download has no adb in it.")
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir()
            for name in names:
                part = Path(name).relative_to("platform-tools")
                if ".." in part.parts or part.is_absolute() or len(part.parts) > 4:
                    continue  # nothing outside the folder
                target = folder / part
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(tools.read(name))
                if os.name != "nt":
                    target.chmod(0o755)
    except zipfile.BadZipFile as err:
        raise AndroidError("The download of the platform-tools is not a zip file.") from err
    finally:
        archive.unlink(missing_ok=True)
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
    return done.returncode, done.stdout, done.stderr


# --------------------------------------------------------------------------
# The package name of an APK (from its binary AndroidManifest.xml)
# --------------------------------------------------------------------------


def apk_package(path: Path) -> str:
    """The package name of an .apk, read from its binary manifest. An error when it is not an app."""
    try:
        with zipfile.ZipFile(path) as apk:
            data = apk.read("AndroidManifest.xml")
    except (zipfile.BadZipFile, KeyError, OSError) as err:
        raise AndroidError("This file is not an Android app (.apk): it has no AndroidManifest.xml.") from err
    try:
        name = _manifest_package(data)
    except (struct.error, IndexError, UnicodeDecodeError) as err:
        raise AndroidError("The manifest of this .apk cannot be read.") from err
    if not PACKAGE.match(name):
        raise AndroidError("The manifest of this .apk has no valid package name.")
    return name


def _manifest_package(data: bytes) -> str:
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
        elif kind == 0x0102:  # a start tag: the first one is <manifest>
            name = struct.unpack_from("<I", data, offset + 20)[0]
            attr_start, attr_size, attr_count = struct.unpack_from("<HHH", data, offset + 24)
            if strings[name] == "manifest":
                for n in range(attr_count):
                    at = offset + 16 + attr_start + n * attr_size
                    _ns, attr_name, raw = struct.unpack_from("<III", data, at)
                    if strings[attr_name] == "package" and raw != 0xFFFFFFFF:
                        return strings[raw]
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
        self.run("disconnect", check_address(serial), timeout=30, check=False)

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

    def shell(self, *args: str, timeout: float = 60, check: bool = True) -> str:
        return self.adb.run("shell", *args, serial=self.serial, timeout=timeout, check=check).decode("utf-8", "replace")

    def info(self) -> dict[str, str]:
        get = {name: self.shell("getprop", prop, timeout=20).strip() for name, prop in
               (("model", "ro.product.model"), ("maker", "ro.product.manufacturer"), ("release", "ro.build.version.release"),
                ("sdk", "ro.build.version.sdk"))}
        width, height = self.size()
        get.update(width=str(width), height=str(height), density=str(self.density()))
        return get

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
        return f"package:{package}" in self.shell("pm", "list", "packages", package, timeout=30).split()

    def install(self, apk: Path) -> None:
        self.adb.run("install", "-r", "-g", str(apk), serial=self.serial, timeout=600)

    def uninstall(self, package: str) -> None:
        self.adb.run("uninstall", package, serial=self.serial, timeout=120, check=False)

    def clear(self, package: str) -> None:
        self.shell("pm", "clear", package, timeout=60)

    def stop(self, package: str) -> None:
        self.shell("am", "force-stop", package, timeout=30, check=False)

    def launch(self, package: str) -> None:
        activity = self.shell("cmd", "package", "resolve-activity", "--brief", "-c", "android.intent.category.LAUNCHER", package,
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
        return bool(self.shell("pidof", package, timeout=20, check=False).strip())

    def clear_log(self) -> None:
        self.adb.run("logcat", "-c", serial=self.serial, timeout=20, check=False)

    def crashes(self, package: str) -> list[str]:
        """The lines of the crash log about this app since the last clear_log()."""
        out = self.adb.run("logcat", "-d", "-b", "crash", serial=self.serial, timeout=30, check=False).decode("utf-8", "replace")
        lines = out.splitlines()
        hits = [n for n, line in enumerate(lines) if f"Process: {package}" in line]
        found: list[str] = []
        for n in hits:
            block = [re.sub(r"^.*?AndroidRuntime:\s?", "", line) for line in lines[max(0, n - 1):n + 8]]
            found += [line for line in block if line.strip()]
        return found[:20]

    def look(self) -> Screen:
        self.shell("uiautomator", "dump", "/sdcard/qa-bot-ui.xml", timeout=60, check=False)
        xml = self.adb.run("exec-out", "cat", "/sdcard/qa-bot-ui.xml", serial=self.serial, timeout=30)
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
