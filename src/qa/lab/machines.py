"""The fixed test machines of the lab, their limits, and the check of this computer.

The lab starts machines only from these templates. A template cannot be changed from a
page or a file: an app chooses only which of them it runs in (a Windows program in the
Wine machine, everything else in the Linux machine).
"""

from __future__ import annotations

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


@dataclass(frozen=True)
class Template:
    name: str
    title: str
    image: str
    folder: str  # its Dockerfile, in qa/lab/images/<folder>
    base: str = ""  # a template that must be built first
    width: int = 1280
    height: int = 800
    cpus: str = "2"
    memory: str = "2g"
    pids: int = 512
    first_window_s: int = 40  # how long the app may take to show its first window


TEMPLATES = {
    "linux": Template("linux", "Linux desktop", "qa-lab/linux:1", "linux"),
    "windows": Template("windows", "Windows programs (Wine)", "qa-lab/windows:1", "windows", base="linux", first_window_s=90),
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

    def __init__(self, docker: Docker | None = None, *, cache_s: float = 20.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.docker = docker or Docker()
        self._cache_s = cache_s
        self._clock = clock
        self._checked: tuple[float, dict[str, Any]] | None = None
        self._build_lock = threading.Lock()

    def check(self, fresh: bool = False) -> dict[str, Any]:
        """What the lab can do now. Kept for a few seconds, because asking Docker takes a moment."""
        if not fresh and self._checked is not None and self._clock() - self._checked[0] < self._cache_s:
            return self._checked[1]
        server, why = self.docker.server()
        images = {name: bool(server) and self.docker.has_image(t.image) for name, t in TEMPLATES.items()}
        binder: bool | None = None
        if server and images["linux"]:
            # Android in Docker (redroid) needs the binder file system of the Linux kernel.
            out = self.docker.run("run", "--rm", "--network", "none", "--entrypoint", "grep", TEMPLATES["linux"].image,
                                  "-cw", "binder", "/proc/filesystems", timeout=60, check=False)
            binder = out.decode("utf-8", "replace").strip() not in ("", "0")
        result = {"cli": self.docker.cli(), "server": server, "why": why, "images": images, "binder": binder}
        self._checked = (self._clock(), result)
        return result

    def ready(self) -> bool:
        return bool(self.check()["server"])

    def ensure(self, template: Template, say: Callable[[str], None] = lambda _text: None) -> None:
        """Build the machine (and the one it is made from) when it is not built yet."""
        with self._build_lock:
            for needed in ([TEMPLATES[template.base]] if template.base else []) + [template]:
                if self.docker.has_image(needed.image):
                    continue
                say(f"Building the {needed.title} test machine. This happens once and can take a few minutes.")
                started = time.monotonic()
                self.docker.build(needed.image, IMAGES / needed.folder)
                say(f"The {needed.title} test machine is built ({time.monotonic() - started:.0f} s).")
            self._checked = None

    def clean(self) -> int:
        """Remove machines that a crash left behind."""
        try:
            return self.docker.remove_all(LABEL)
        except LabError:
            return 0
