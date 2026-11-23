"""The command runners: HostRunner (no isolation) and PodmanRunner.

Both implement ``qa.runner.CommandRunner``. ``make_runner`` picks one from
the config. It never falls back from podman to the host.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from qa import winjob
from qa.models import SandboxConfig, SandboxLevel
from qa.runner import EXIT_NOT_FOUND, EXIT_TIMEOUT, CommandResult, CommandRunner, RunnerError

OUTPUT_CAP_BYTES = 1_000_000  # per stream; the END of the output is kept
EXIT_CANNOT_START = 126  # the program exists but cannot be started
PODMAN_EXIT_ERROR = 125  # podman itself failed
KILL_TIMEOUT_S = 30.0
DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin"
IS_WINDOWS = os.name == "nt"

# Windows programs do not start without these system variables. They hold
# folder names and machine facts, no tokens.
_WINDOWS_ENV = (
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "PATHEXT", "COMSPEC",
    "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS",
)  # fmt: skip
_WINDOWS_PROGRAM_ENDINGS = ".COM;.EXE;.BAT;.CMD"

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_BAD_PATH_CHARS = (":", "\n", "\r", "\0")


@dataclass(frozen=True)
class ProcessOutput:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False


# Starts one process and waits for it: (argv, timeout in seconds) -> output.
# It raises FileNotFoundError when argv[0] does not exist.
ProcessStarter = Callable[[Sequence[str], float], ProcessOutput]


def _read_tail(stream: IO[bytes]) -> str:
    """Read at most OUTPUT_CAP_BYTES from the end of a file."""
    size = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, size - OUTPUT_CAP_BYTES))
    return stream.read().decode("utf-8", "replace")


def _kill_tree_windows(pid: int) -> None:
    """Stop a running process and every process below it, by parent links.

    The job normally does this. But Windows lets some programs leave a
    job: a Python from the Microsoft Store does. So while the process
    still runs, its whole tree is stopped by its parent links too.
    """
    taskkill = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "taskkill.exe")
    try:
        subprocess.run(  # noqa: S603 - fixed system program, argv list, no shell
            [taskkill, "/F", "/T", "/PID", str(pid)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=KILL_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _kill_group(proc: subprocess.Popen[bytes], job: int | None = None) -> None:
    # The process is the leader of its own group (on Windows: it is in
    # its own job), so this also stops its children.
    #
    # Known limit on Windows: when the process has ended by itself and
    # has left a child behind, the job stops that child only if the child
    # could not leave the job. A Microsoft Store Python can leave it.
    if IS_WINDOWS:
        if proc.poll() is None:
            _kill_tree_windows(proc.pid)
        if job is not None:
            winjob.end_job(job)
        proc.kill()  # does nothing when the process has already ended
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.wait()


def _run_process(
    argv: Sequence[str], timeout_s: float, *, cwd: Path | None, env: Mapping[str, str]
) -> ProcessOutput:
    """Run argv without a shell. Output goes to temp files, so a command
    that prints a lot cannot fill the memory."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        job = winjob.new_job() if IS_WINDOWS else None
        try:
            proc = subprocess.Popen(  # noqa: S603 - argv list, no shell
                list(argv),
                cwd=cwd,
                env=dict(env),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=True,  # has no effect on Windows; the job does this work there
            )
        except BaseException:
            if job is not None:
                winjob.end_job(job)
            raise
        if job is not None:
            winjob.add_process(job, proc.pid)
        timed_out = False
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            _kill_group(proc, job)
        return ProcessOutput(proc.returncode, _read_tail(out), _read_tail(err), timed_out)


def _find_program_windows(name: str, search_path: str) -> str | None:
    """Find a program by name in the folders of ``search_path`` only.

    Windows itself would look in the folder of the running Python and in
    the current folder first. So it could start another "python" than the
    one on PATH, or a program that lies in the folder you happen to be in.
    A name that already has a folder part is returned unchanged.
    """
    if any(sep in name for sep in ("/", "\\", ":")):
        return name
    endings = [e.lower() for e in os.environ.get("PATHEXT", _WINDOWS_PROGRAM_ENDINGS).split(";") if e]
    has_ending = name.lower().endswith(tuple(endings))
    candidates = [name] if has_ending else [name + ending for ending in endings]
    for folder in search_path.split(os.pathsep):
        folder = folder.strip('"')
        if not os.path.isabs(folder):
            continue  # an empty or relative entry would mean "the current folder"
        for candidate in candidates:
            full = os.path.join(folder, candidate)
            if os.path.isfile(full):
                return full
    return None


def _check_argv(argv: Sequence[str]) -> list[str]:
    args = [str(a) for a in argv]
    if not args or not args[0]:
        raise RunnerError("The command is empty.")
    if any("\0" in a for a in args):
        raise RunnerError("The command contains a NUL character.")
    return args


def _check_env(env: Mapping[str, str] | None) -> dict[str, str]:
    checked: dict[str, str] = {}
    for name, value in (env or {}).items():
        if not _ENV_NAME.fullmatch(name):
            raise RunnerError("An environment variable name is not valid.")
        if "\0" in value:
            raise RunnerError(f"The value of environment variable {name} contains a NUL character.")
        checked[name] = value
    return checked


class HostRunner:
    """Runs commands on this machine. NOT a sandbox."""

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
        args = _check_argv(argv)
        if not Path(cwd).is_dir():
            raise RunnerError(f"The working directory does not exist: {cwd}")
        # Only PATH comes from the host. Tokens in the user's shell must
        # not reach the tests.
        full_env = {"PATH": os.environ.get("PATH", DEFAULT_PATH)}
        if IS_WINDOWS:
            full_env.update({name: os.environ[name] for name in _WINDOWS_ENV if name in os.environ})
        full_env.update(_check_env(env))
        start_args = args
        if IS_WINDOWS:
            program = _find_program_windows(args[0], full_env["PATH"])
            if program is None:
                return CommandResult(argv=args, exit_code=EXIT_NOT_FOUND, stderr=f"program not found: {args[0]}")
            start_args = [program, *args[1:]]
        start = time.monotonic()
        try:
            out = _run_process(start_args, timeout_s, cwd=Path(cwd), env=full_env)
        except FileNotFoundError:
            return CommandResult(argv=args, exit_code=EXIT_NOT_FOUND, stderr=f"program not found: {args[0]}")
        except OSError as exc:
            return CommandResult(argv=args, exit_code=EXIT_CANNOT_START, stderr=f"cannot start program: {exc.strerror}")
        return _to_result(args, out, time.monotonic() - start)

    def describe(self) -> str:
        return "sandbox: none (commands run on this machine, not isolated)"


def _to_result(args: list[str], out: ProcessOutput, duration_s: float) -> CommandResult:
    return CommandResult(
        argv=args,
        exit_code=EXIT_TIMEOUT if out.timed_out else out.exit_code,
        stdout=out.stdout,
        stderr=out.stderr,
        duration_s=duration_s,
        timed_out=out.timed_out,
    )


def _start_podman(argv: Sequence[str], timeout_s: float) -> ProcessOutput:
    # Podman itself needs the host environment (HOME, XDG_RUNTIME_DIR) to
    # find the rootless storage. It does not pass it into the container.
    return _run_process(argv, timeout_s, cwd=None, env=os.environ)


def _check_mount(path: Path) -> str:
    text = str(path)
    if any(c in text for c in _BAD_PATH_CHARS):
        # ":" separates the fields of --volume. A path with ":" could add
        # mount options.
        raise RunnerError("A mount path contains a character that is not allowed (':' or a line break).")
    if not Path(text).is_absolute():
        raise RunnerError(f"A mount path is not absolute: {text}")
    if os.path.normpath(text) != text:
        raise RunnerError(f"A mount path is not in its simple form: {text}")
    if not Path(text).exists():
        raise RunnerError(f"A mount path does not exist: {text}")
    return text


def _short(text: str, limit: int = 500) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[-limit:]


class PodmanRunner:
    """Runs each command in a new rootless podman container, no network."""

    def __init__(
        self,
        image: str,
        *,
        memory: str = "2g",
        cpus: float = 2.0,
        pids_limit: int = 512,
        gvisor_runtime: str | None = None,
        podman: str = "podman",
        allow_root: bool = False,
        starter: ProcessStarter = _start_podman,
    ) -> None:
        if not image or image.startswith("-") or any(c.isspace() for c in image):
            raise RunnerError("The sandbox image name is empty or not valid.")
        # Windows has no "root" user of this kind, and no os.geteuid.
        is_root = hasattr(os, "geteuid") and os.geteuid() == 0
        if is_root and not allow_root:
            raise RunnerError("The podman sandbox must not run as root. Run the tool as a normal user.")
        self._image = image
        self._memory = memory
        self._cpus = cpus
        self._pids_limit = pids_limit
        self._runtime = gvisor_runtime
        self._podman = podman
        self._starter = starter
        self.level = SandboxLevel.GVISOR if gvisor_runtime else SandboxLevel.BASIC

    def describe(self) -> str:
        if self._runtime:
            return "sandbox: gvisor (rootless podman with gVisor, no network)"
        return "sandbox: basic (rootless podman, no network)"

    def build_argv(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        writable_dirs: Sequence[Path] = (),
        readonly_dirs: Sequence[Path] = (),
        env: Mapping[str, str] | None = None,
        name: str,
    ) -> list[str]:
        """The full "podman run" command line. Raises RunnerError for bad input."""
        args = _check_argv(argv)
        mounts = self._mounts(cwd, writable_dirs, readonly_dirs)
        cmd = [self._podman]
        if self._runtime:
            cmd += ["--runtime", self._runtime]  # a global podman option: before "run"
        cmd += [
            "run", "--rm", "--name", name,
            "--pull", "never",  # never download an image during a run
            "--network", "none",
            "--read-only",
            "--cap-drop", "all",
            "--security-opt", "no-new-privileges",
            "--http-proxy=false",  # default true would copy host proxy variables
            "--pids-limit", str(self._pids_limit),
            "--memory", self._memory,
            "--cpus", str(self._cpus),
            "--tmpfs", "/tmp",
        ]  # fmt: skip
        for path, mode in mounts:
            cmd += ["--volume", f"{path}:{path}:{mode}"]
        cmd += ["--workdir", str(cwd)]
        for key, value in _check_env(env).items():
            cmd += ["--env", f"{key}={value}"]
        return [*cmd, self._image, *args]

    @staticmethod
    def _mounts(cwd: Path, writable: Sequence[Path], readonly: Sequence[Path]) -> list[tuple[str, str]]:
        modes: dict[str, str] = {}
        for path in (cwd, *readonly):
            modes[_check_mount(Path(path))] = "ro"
        for path in writable:
            modes[_check_mount(Path(path))] = "rw"
        if not Path(cwd).is_dir():
            raise RunnerError(f"The working directory does not exist: {cwd}")
        # Sorted: a parent folder comes before a folder inside it.
        return sorted(modes.items())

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
        name = f"qa-{secrets.token_hex(8)}"
        cmd = self.build_argv(
            argv, cwd=cwd, writable_dirs=writable_dirs, readonly_dirs=readonly_dirs, env=env, name=name
        )
        args = [str(a) for a in argv]
        start = time.monotonic()
        try:
            out = self._starter(cmd, float(timeout_s))
        except FileNotFoundError as exc:
            raise RunnerError("podman was not found. Install podman, then run again.") from exc
        if out.timed_out:
            self._kill(name)
        elif out.exit_code == PODMAN_EXIT_ERROR:
            raise RunnerError(f"podman failed: {_short(out.stderr)}")
        return _to_result(args, out, time.monotonic() - start)

    def _kill(self, name: str) -> None:
        # Stopping the podman client does not stop the container. --rm
        # removes it after the kill.
        try:
            self._starter([self._podman, "kill", name], KILL_TIMEOUT_S)
        except OSError:
            pass


def make_runner(config: SandboxConfig) -> CommandRunner:
    """Build the runner the config asks for. Never a weaker one."""
    if config.backend == "none":
        return HostRunner()
    if IS_WINDOWS:
        # The sandbox mounts each folder at the same path inside the Linux
        # container. A Windows path with a drive letter cannot be mounted
        # like that.
        raise RunnerError(
            "The podman sandbox needs Linux. On Windows, run the tool inside a Linux virtual machine or WSL2, "
            'or set sandbox.backend to "none" to run without a sandbox.'
        )
    podman = shutil.which("podman")
    if podman is None:
        raise RunnerError(
            'podman was not found. Install podman, or set sandbox.backend to "none" to run without a sandbox.'
        )
    if not config.image:
        raise RunnerError("No sandbox image is set. Set sandbox.image to a container image with your test tools.")
    return PodmanRunner(
        config.image,
        memory=config.memory,
        cpus=config.cpus,
        pids_limit=config.pids_limit,
        gvisor_runtime=_find_gvisor(config.gvisor),
        podman=podman,
    )


def _find_gvisor(mode: str) -> str | None:
    if mode == "off":
        return None
    runsc = shutil.which("runsc")
    if runsc is None and mode == "on":
        raise RunnerError('gVisor (runsc) was not found. Install gVisor, or set sandbox.gvisor to "auto" or "off".')
    return runsc
