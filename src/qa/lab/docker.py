"""A small, strict wrapper around the Docker command line.

Every call is a list of arguments, never a shell line, so nothing that comes from an app
or a file name can become a command. The lab starts containers only from the fixed
templates in qa.lab.machines.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import tarfile
from collections.abc import Callable
from pathlib import Path

Call = Callable[[list[str], bytes | None, float], tuple[int, bytes, bytes]]


class LabError(Exception):
    """Docker, or a test machine, cannot be used."""


def find_docker() -> str:
    """The docker program: on the PATH, or where Docker Desktop puts it on Windows.

    A program that was started before Docker Desktop was installed has an old PATH.
    """
    found = shutil.which("docker")
    if found:
        return found
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles", ""), r"C:\Program Files"):
            candidate = Path(base) / "Docker" / "Docker" / "resources" / "bin" / "docker.exe"
            if base and candidate.is_file():
                return str(candidate)
    return ""


def _subprocess(args: list[str], data: bytes | None, timeout: float) -> tuple[int, bytes, bytes]:
    env = None
    if os.path.isabs(args[0]):
        # The helpers of docker (for example docker-credential-desktop) sit next to it.
        env = {**os.environ, "PATH": os.path.dirname(args[0]) + os.pathsep + os.environ.get("PATH", "")}
    try:
        done = subprocess.run(  # noqa: S603 - an argument list of this module, no shell
            args, input=data, capture_output=True, timeout=timeout, check=False, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError as err:
        raise LabError("Docker is not installed on this machine.") from err
    except subprocess.TimeoutExpired as err:
        raise LabError(f"Docker did not answer within {timeout:.0f} seconds.") from err
    return done.returncode, done.stdout, done.stderr


def _said(raw: bytes, limit: int = 400) -> str:
    """What docker said, in one line. A long answer (a build) keeps its end: the error is there."""
    text = " ".join(raw.decode("utf-8", "replace").split())
    return text if len(text) <= limit else "…" + text[-(limit - 1):]


class Docker:
    def __init__(self, call: Call | None = None, exe: str | None = None) -> None:
        self._fake = call is not None
        self.exe = exe or find_docker() or "docker"
        self._call = call or _subprocess

    def cli(self) -> str:
        """The path of the docker program, or "" when there is none."""
        if self._fake:
            return self.exe
        return shutil.which(self.exe) or ""

    def run(self, *args: str, data: bytes | None = None, timeout: float = 60, check: bool = True) -> bytes:
        code, out, err = self._call([self.exe, *args], data, timeout)
        if check and code != 0:
            raise LabError(_said(err) or f"docker {args[0] if args else ''} failed (exit code {code}).")
        return out

    # ------------------------------------------------------------ the engine

    def server(self) -> tuple[dict[str, str], str]:
        """(facts of the Docker engine, "") or ({}, why it cannot be used)."""
        if not self.cli():
            return {}, "Docker is not installed on this machine."
        down = "The Docker engine does not answer. Start Docker Desktop (or the docker service) and wait until it runs."
        try:
            code, out, err = self._call([self.exe, "version", "--format", "{{.Server.Version}}|{{.Server.Os}}|{{.Server.Arch}}"], None, 20)
        except LabError as problem:
            return {}, f"{down} ({problem})"
        version, system, arch = (out.decode("utf-8", "replace").strip().split("|") + ["", ""])[:3]
        if code != 0 or not version:
            return {}, _said(err) or down
        facts = {"version": version, "os": system, "arch": arch}
        try:
            code, out, _err = self._call([self.exe, "info", "--format", "{{.KernelVersion}}|{{.NCPU}}|{{.MemTotal}}"], None, 30)
        except LabError:
            code = 1
        if code == 0:
            kernel, cpus, memory = (out.decode("utf-8", "replace").strip().split("|") + ["", ""])[:3]
            facts.update(kernel=kernel, cpus=cpus, memory_gb=f"{int(memory) / 1024**3:.1f}" if memory.isdigit() else "")
        return facts, ""

    def has_image(self, name: str) -> bool:
        code, _out, _err = self._call([self.exe, "image", "inspect", "--format", "{{.Id}}", name], None, 30)
        return code == 0

    def build(self, name: str, context: Path, *, target: str = "", timeout: float = 3600) -> None:
        self.run("build", "--tag", name, *(["--target", target] if target else []), str(context), timeout=timeout)

    # ------------------------------------------------------------ containers

    def start(self, args: list[str]) -> str:
        """Start a container (the arguments come from qa.lab.machines) and give its id."""
        out = self.run(*args, timeout=120).decode("utf-8", "replace").strip()
        if not out:
            raise LabError("Docker started no machine.")
        return out.splitlines()[-1][:64]

    def exec(self, container: str, *command: str, user: str = "tester", data: bytes | None = None,
             timeout: float = 60, check: bool = True) -> bytes:
        args = ["exec", *(["-i"] if data is not None else []), "--user", user, container, *command]
        return self.run(*args, data=data, timeout=timeout, check=check)

    def put(self, container: str, folder: str, files: dict[str, Path]) -> None:
        """Copy files into a folder of the machine (as a tar stream: no local path is parsed by docker)."""
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            for name, source in files.items():
                info = tar.gettarinfo(str(source), arcname=name)
                info.mode, info.uid, info.gid, info.uname, info.gname = 0o755, 1000, 1000, "tester", "tester"
                with source.open("rb") as handle:
                    tar.addfile(info, handle)
        self.run("cp", "-", f"{container}:{folder}", data=buffer.getvalue(), timeout=600)

    def remove(self, container: str) -> None:
        self.run("rm", "--force", container, timeout=60, check=False)

    def remove_all(self, label: str) -> int:
        """Remove every container with this label (left over after a crash). How many there were."""
        out = self.run("ps", "--all", "--quiet", "--filter", f"label={label}", timeout=30, check=False)
        ids = out.decode("utf-8", "replace").split()
        for container in ids:
            self.remove(container)
        return len(ids)
