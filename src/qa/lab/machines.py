"""The fixed test machines of the lab, their limits, and the check of this computer.

The lab starts machines only from these templates. A template cannot be changed from a
page or a file: an app chooses only which of them it runs in (a Windows program in the
Wine machine, everything else in the Linux machine).
"""

from __future__ import annotations

import functools
import hashlib
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from qa.lab.docker import Docker, LabError

IMAGES = Path(__file__).parent / "images"
LABEL = "qa.lab=1"


@functools.lru_cache(maxsize=None)
def _content(folder: str) -> str:
    """A fingerprint of the files of a machine (line ends do not count)."""
    digest = hashlib.sha256()
    for path in sorted((IMAGES / folder).rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(IMAGES).as_posix().encode("utf-8") + b"\0")
            digest.update(path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()


@dataclass(frozen=True)
class Template:
    name: str
    title: str
    repo: str  # the image name without its tag
    folder: str  # its Dockerfile, in qa/lab/images/<folder>
    target: str  # the stage of the Dockerfile
    width: int = 1280
    height: int = 800
    cpus: str = "2"
    memory: str = "2g"
    pids: int = 512
    first_window_s: int = 40  # how long the app may take to show its first window

    @property
    def image(self) -> str:
        """The image with a tag made from its files: a new version of the files builds a new machine."""
        seed = f"{_content(self.folder)}:{self.target}"
        return f"{self.repo}:{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:12]}"


TEMPLATES = {
    "linux": Template("linux", "Linux desktop", "qa-lab/linux", "desktop", "linux"),
    "windows": Template("windows", "Windows programs (Wine)", "qa-lab/windows", "desktop", "windows", first_window_s=90),
}

# The kinds of file each machine takes. A file of another kind is refused.
APP_FILES = {
    "windows": (".exe", ".msi"),
    "linux": (".appimage", ".deb", ".py", ".run", ".bin", ".sh"),
}


def template_for(file_name: str) -> Template | None:
    lower = file_name.lower()
    for name, endings in APP_FILES.items():
        if lower.endswith(endings):
            return TEMPLATES[name]
    return None


def run_args(template: Template, name: str) -> list[str]:
    """The `docker run` arguments of a fresh machine. No network, hard limits, no extra rights."""
    return [
        "run", "--detach", "--rm", "--init",
        "--name", name, "--label", LABEL, "--hostname", "test-machine",
        "--network", "none",
        "--cpus", template.cpus, "--memory", template.memory, "--memory-swap", template.memory,
        "--pids-limit", str(template.pids),
        "--cap-drop", "ALL", "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER",  # dpkg needs these three
        "--security-opt", "no-new-privileges",
        "--shm-size", "256m",
        "--env", f"QA_SCREEN={template.width}x{template.height}",
        template.image,
    ]


def machine_name(template: Template) -> str:
    return f"qa-lab-{template.name}-{uuid.uuid4().hex[:10]}"


class Lab:
    """The lab of this computer: what it can run, and building its machines."""

    BUILD_TRIES = 3
    BUILD_PAUSE_S = 20.0

    def __init__(self, docker: Docker | None = None, *, cache_s: float = 20.0, wait_s: float = 3.0,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
        self.docker = docker or Docker()
        self._sleep = sleep
        self._cache_s = cache_s
        self._wait_s = wait_s
        self._clock = clock
        self._checked: tuple[float, dict[str, Any]] | None = None
        self._lock = threading.Lock()
        self._asking: threading.Thread | None = None
        self._build_lock = threading.Lock()

    def check(self, fresh: bool = False) -> dict[str, Any]:
        """What the lab can do now.

        fresh: ask Docker now and wait for the answer (the worker and `qa lab check` do).
        Otherwise a page gets the answer of the last few seconds; a new question to Docker
        runs in the background, and a page waits for it a few seconds at most. A Docker
        engine that is starting can take a minute to answer, and a page must not hang.
        """
        if fresh:
            return self._ask()
        with self._lock:
            if self._checked is not None and self._clock() - self._checked[0] < self._cache_s:
                return self._checked[1]
            if self._asking is None or not self._asking.is_alive():
                self._asking = threading.Thread(target=self._ask, name="lab-check", daemon=True)
                self._asking.start()
            asking = self._asking
        asking.join(self._wait_s)
        with self._lock:
            if self._checked is not None and not asking.is_alive():
                return self._checked[1]
            if self._checked is not None:
                return self._checked[1]  # the last answer, while Docker is slow
        return {"cli": self.docker.cli(), "server": {}, "why": "QA Bot is still asking Docker (it answers slowly while it starts).",
                "images": {name: False for name in TEMPLATES}, "binder": None}

    def _ask(self) -> dict[str, Any]:
        server, why = self.docker.server()
        images = {name: False for name in TEMPLATES}
        binder: bool | None = None
        try:
            images = {name: bool(server) and self.docker.has_image(t.image) for name, t in TEMPLATES.items()}
            if server and images["linux"]:
                # Android in Docker (redroid) needs the binder file system of the Linux kernel.
                out = self.docker.run("run", "--rm", "--network", "none", "--entrypoint", "grep", TEMPLATES["linux"].image,
                                      "-cw", "binder", "/proc/filesystems", timeout=60, check=False)
                binder = out.decode("utf-8", "replace").strip() not in ("", "0")
        except LabError:
            pass  # a slow engine: the facts that are known are shown
        result = {"cli": self.docker.cli(), "server": server, "why": why, "images": images, "binder": binder}
        with self._lock:
            self._checked = (self._clock(), result)
        return result

    def ready(self) -> bool:
        return bool(self.check()["server"])

    def ensure(self, template: Template, say: Callable[[str], None] = lambda _text: None) -> None:
        """Build the machine when it is not built yet (or when its files changed)."""
        with self._build_lock:
            if not self.docker.has_image(template.image):
                say(f"Building the {template.title} test machine. This happens once and can take a few minutes.")
                started = time.monotonic()
                for attempt in range(1, self.BUILD_TRIES + 1):
                    try:
                        self.docker.build(template.image, IMAGES / template.folder, target=template.target)
                        break
                    except LabError as err:
                        if attempt == self.BUILD_TRIES:
                            raise
                        # Mostly the network (a download of a package stopped). The parts that
                        # are built stay in the cache of Docker, so the next try goes on from there.
                        say(f"The build stopped ({err}). Trying again ({attempt + 1} of {self.BUILD_TRIES}).")
                        self._sleep(self.BUILD_PAUSE_S)
                say(f"The {template.title} test machine is built ({time.monotonic() - started:.0f} s).")
                self._drop_old(template)
            with self._lock:
                self._checked = None

    def _drop_old(self, template: Template) -> None:
        """Remove the images of older versions of a machine (they only take disk space)."""
        try:
            out = self.docker.run("images", template.repo, "--format", "{{.Tag}}", timeout=30, check=False)
            for tag in out.decode("utf-8", "replace").split():
                if tag != "<none>" and f"{template.repo}:{tag}" != template.image:
                    self.docker.run("rmi", f"{template.repo}:{tag}", timeout=120, check=False)
        except LabError:
            pass

    def clean(self) -> int:
        """Remove machines that a crash left behind."""
        try:
            return self.docker.remove_all(LABEL)
        except LabError:
            return 0
