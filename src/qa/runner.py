"""Contract for running commands. Implementations live in qa.sandbox.

Every test command and every scanner goes through a ``CommandRunner``.
Nothing else in the tool may start a project command directly.

Contract (all implementations must keep it):

* **Same paths inside and outside.** A directory is visible inside the
  sandbox at the same absolute path as on the host. Callers never translate
  paths.
* **Read-only by default.** ``cwd`` and every path in ``readonly_dirs`` can
  be read but not written. Only paths in ``writable_dirs`` can be written.
* **No network.** The command cannot reach any network.
* **Clean environment.** The host environment is NOT passed through. The
  command gets only the variables in ``env`` plus a minimal ``PATH``.
* **Never raises for a failing command.** A non-zero exit code or a timeout
  is reported in ``CommandResult``. An exception means the runner itself is
  broken (for example: the container tool is missing).
* **No silent downgrade.** ``level`` is the real isolation level. A runner
  never does its work with a weaker wall than ``level`` says.

The ``none`` backend cannot keep the read-only, no-network and
clean-environment rules: it runs on the host. It must say so in
``describe()``, and its ``level`` is ``SandboxLevel.NONE``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel

from qa.models import SandboxLevel


EXIT_NOT_FOUND = 127  # the program in argv[0] does not exist in the sandbox
EXIT_TIMEOUT = -1  # the command was stopped because it ran too long
EXIT_OUTPUT_LIMIT = -2  # the command was stopped because it printed too much


class CommandResult(BaseModel):
    argv: list[str]
    # The program's own exit code, or EXIT_NOT_FOUND, EXIT_TIMEOUT or
    # EXIT_OUTPUT_LIMIT. A caller must treat the last two as "the command
    # did not finish": its results are not complete.
    # Every runner reports a missing program as EXIT_NOT_FOUND (the same
    # number a shell and a container tool use), so callers can tell
    # "scanner not installed" from "scanner failed".
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    duration_s: float = 0.0
    timed_out: bool = False


class RunnerError(RuntimeError):
    """The runner itself is broken. The pipeline must stop the run."""


@runtime_checkable
class CommandRunner(Protocol):
    level: SandboxLevel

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
        """Run ``argv`` with ``cwd`` as working directory. See module docstring."""
        ...

    def describe(self) -> str:
        """One line for the report, for example
        ``"sandbox: basic (rootless podman, no network)"``."""
        ...
