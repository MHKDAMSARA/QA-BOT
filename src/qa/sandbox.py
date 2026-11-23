"""Command runners. See qa.runner for the contract.

* ``HostRunner``  - runs on this machine. NOT isolated. Works on every OS.
* ``PodmanRunner`` - rootless container, no network. Linux only.
  NOT tested with a real podman yet (it was not installed on the build
  machine). Its command line is checked by tests with a fake starter.

There is no automatic fallback from podman to the host.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from qa.models import SandboxConfig, SandboxLevel
from qa.runner import EXIT_NOT_FOUND, EXIT_TIMEOUT, CommandResult, CommandRunner, RunnerError

MAX_OUTPUT = 1_000_000  # characters kept from stdout and from stderr (the end is kept)
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Windows programs do not start without these. They hold no secrets.
_WINDOWS_ENV = ("SYSTEMROOT", "SYSTEMDRIVE", "TEMP", "TMP", "PATHEXT", "COMSPEC")


def _tail(text: str) -> str:
    return text if len(text) <= MAX_OUTPUT else text[-MAX_OUTPUT:]


def _check_env(env: Mapping[str, str] | None) -> dict[str, str]:
    env = dict(env or {})
    for name, value in env.items():
        if not _ENV_NAME.match(name) or "\x00" in value:
            raise RunnerError(f'The environment variable name "{name}" is not allowed.')
    return env


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False, timeout=30
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _start(argv: list[str], cwd: Path | None, env: dict[str, str], timeout_s: int) -> CommandResult:
    """Start a process without a shell and wait for it."""
    start = time.monotonic()
    options: dict[str, object] = {}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    try:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", **options,  # type: ignore[call-overload]
        )
    except (FileNotFoundError, NotADirectoryError, PermissionError) as exc:
        return CommandResult(argv=argv, exit_code=EXIT_NOT_FOUND, stderr=type(exc).__name__)
    try:
        out, err = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out, err = "", ""
        return CommandResult(
            argv=argv, exit_code=EXIT_TIMEOUT, stdout=_tail(out or ""), stderr=_tail(err or ""),
            duration_s=time.monotonic() - start, timed_out=True,
        )
    return CommandResult(
        argv=argv, exit_code=proc.returncode, stdout=_tail(out or ""), stderr=_tail(err or ""),
        duration_s=time.monotonic() - start,
    )


class HostRunner:
    """Runs commands on this machine. Not a sandbox."""

    level = SandboxLevel.NONE

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        writable_dirs: Sequence[Path] = (),
        readonly_dirs: Sequence[Path] = (),
        timeout_s: int = 600,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        # Only PATH is taken from the host, so tokens in your shell do not
        # reach the tests.
        full_env = {"PATH": os.environ.get("PATH", os.defpath)}
        if os.name == "nt":
            full_env.update({k: os.environ[k] for k in _WINDOWS_ENV if k in os.environ})
        full_env.update(_check_env(env))
        command = [str(a) for a in argv]
        # Find the program on PATH ourselves. Windows would look in the
        # folder of the running Python first and could start another
        # "python" than the one on PATH.
        if command and not any(sep in command[0] for sep in ("/", "\\")):
            found = shutil.which(command[0], path=full_env["PATH"])
            if found is None:
                return CommandResult(argv=command, exit_code=EXIT_NOT_FOUND, stderr="FileNotFoundError")
            started = _start([found, *command[1:]], Path(cwd), full_env, timeout_s)
            return started.model_copy(update={"argv": command})
        return _start(command, Path(cwd), full_env, timeout_s)

    def describe(self) -> str:
        return "sandbox: none (commands run on this machine, not isolated)"


Starter = Callable[[list[str], int], CommandResult]


def _podman_start(argv: list[str], timeout_s: int) -> CommandResult:
    return _start(argv, None, {"PATH": os.environ.get("PATH", os.defpath)}, timeout_s)


def _mount_path(path: Path) -> str:
    text = str(path)
    if not path.is_absolute() or not path.exists():
        raise RunnerError(f"The folder {text!r} must be an existing absolute path.")
    if any(ch in text for ch in ":,\n\r\x00"):
        raise RunnerError(f"The folder {text!r} has a character that is not allowed in a mount.")
    return text


class PodmanRunner:
    """Rootless podman container: no network, read-only, no capabilities."""

    def __init__(
        self,
        config: SandboxConfig,
        *,
        use_gvisor: bool = False,
        starter: Starter = _podman_start,
        allow_root: bool = False,
    ) -> None:
        if not config.image:
            raise RunnerError('Set "image" in the [sandbox] part of qa.toml. The podman sandbox needs a container image.')
        geteuid = getattr(os, "geteuid", None)
        if geteuid is not None and geteuid() == 0 and not allow_root:
            raise RunnerError("The podman sandbox must not run as root. Run the tool as a normal user.")
        self._config = config
        self._gvisor = use_gvisor
        self._starter = starter
        self.level = SandboxLevel.GVISOR if use_gvisor else SandboxLevel.BASIC

    def build_argv(
        self,
        argv: Sequence[str],
        cwd: Path,
        writable_dirs: Sequence[Path],
        readonly_dirs: Sequence[Path],
        env: Mapping[str, str] | None,
        name: str,
    ) -> list[str]:
        c = self._config
        cmd = [
            "podman", "run", "--rm", "--name", name,
            "--network", "none", "--read-only", "--cap-drop", "all",
            "--security-opt", "no-new-privileges",
            "--pids-limit", str(c.pids_limit), "--memory", c.memory, "--cpus", str(c.cpus),
            "--tmpfs", "/tmp:rw,nosuid,nodev",
        ]
        if self._gvisor:
            cmd += ["--runtime", "runsc"]
        writable = {_mount_path(Path(p)) for p in writable_dirs}
        for path in dict.fromkeys([_mount_path(Path(cwd)), *(_mount_path(Path(p)) for p in readonly_dirs)]):
            if path not in writable:
                cmd += ["--volume", f"{path}:{path}:ro"]
        for path in sorted(writable):
            cmd += ["--volume", f"{path}:{path}:rw"]
        cmd += ["--workdir", _mount_path(Path(cwd))]
        for key, value in _check_env(env).items():
            cmd += ["--env", f"{key}={value}"]
        cmd.append(str(c.image))
        cmd += [str(a) for a in argv]
        return cmd

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        writable_dirs: Sequence[Path] = (),
        readonly_dirs: Sequence[Path] = (),
        timeout_s: int = 600,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        name = f"qa-{uuid.uuid4().hex[:16]}"
        cmd = self.build_argv(argv, cwd, writable_dirs, readonly_dirs, env, name)
        result = self._starter(cmd, timeout_s)
        user_argv = [str(a) for a in argv]
        if result.timed_out:
            self._starter(["podman", "kill", name], 30)
            return result.model_copy(update={"argv": user_argv})
        if result.exit_code == EXIT_NOT_FOUND and not result.stdout and result.stderr in (
            "FileNotFoundError", "NotADirectoryError", "PermissionError"
        ):
            raise RunnerError("podman could not be started.")
        if result.exit_code == 125:
            raise RunnerError("podman could not start the container: " + result.stderr.strip()[-300:])
        return result.model_copy(update={"argv": user_argv})

    def describe(self) -> str:
        if self._gvisor:
            return "sandbox: gvisor (rootless podman with gVisor, no network)"
        return "sandbox: basic (rootless podman, no network)"


def make_runner(config: SandboxConfig, *, which: Callable[[str], str | None] = shutil.which) -> CommandRunner:
    """Make the runner that qa.toml asks for. Never falls back to a weaker one."""
    if config.backend == "none":
        return HostRunner()
    if os.name == "nt":
        raise RunnerError(
            'The podman sandbox needs Linux. On Windows run the tool inside WSL2, '
            'or set backend = "none" in qa.toml (then commands are not isolated).'
        )
    if which("podman") is None:
        raise RunnerError(
            'podman is not installed. Install podman, or set backend = "none" in qa.toml '
            "(then commands are not isolated)."
        )
    has_runsc = which("runsc") is not None
    if config.gvisor == "on" and not has_runsc:
        raise RunnerError('gvisor = "on" in qa.toml, but runsc (gVisor) is not installed.')
    use_gvisor = config.gvisor == "on" or (config.gvisor == "auto" and has_runsc)
    return PodmanRunner(config, use_gvisor=use_gvisor)
