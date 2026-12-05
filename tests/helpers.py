"""Shared test helpers. Not part of the tool."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from qa.models import SandboxLevel
from qa.runner import EXIT_NOT_FOUND, EXIT_TIMEOUT, CommandResult
from qa.sandbox import _WINDOWS_ENV


class LocalRunner:
    """A CommandRunner for tests: runs the command on this machine.

    It keeps the parts of the contract that tests rely on (clean
    environment, exit code 127 for a missing program, -1 on timeout). It is
    NOT a sandbox.
    """

    level = SandboxLevel.NONE

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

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
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        full_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if os.name == "nt":  # as HostRunner: without SYSTEMROOT a Windows Python cannot even load its sockets (WinError 10106)
            full_env.update({name: os.environ[name] for name in _WINDOWS_ENV if name in os.environ})
        full_env.update(env or {})
        start = time.monotonic()
        try:
            proc = subprocess.run(
                argv, cwd=cwd, env=full_env, capture_output=True, text=True, timeout=timeout_s, check=False
            )
        except FileNotFoundError as exc:
            return CommandResult(argv=argv, exit_code=EXIT_NOT_FOUND, stderr=str(exc))
        except subprocess.TimeoutExpired as exc:
            return CommandResult(
                argv=argv,
                exit_code=EXIT_TIMEOUT,
                stdout=(exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""),
                stderr="timed out",
                duration_s=time.monotonic() - start,
                timed_out=True,
            )
        return CommandResult(
            argv=argv,
            exit_code=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            duration_s=time.monotonic() - start,
        )

    def describe(self) -> str:
        return "sandbox: none (test helper, runs on this machine)"
