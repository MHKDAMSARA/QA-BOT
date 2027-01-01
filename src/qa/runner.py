from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel

from qa.models import SandboxLevel

EXIT_NOT_FOUND = 127
EXIT_TIMEOUT = -1
EXIT_OUTPUT_LIMIT = -2


class CommandResult(BaseModel):
    argv: list[str]
    exit_code: int
    stdout: str = ''
    stderr: str = ''
    duration_s: float = 0.0
    timed_out: bool = False


class RunnerError(RuntimeError):
    pass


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
    ) -> CommandResult: ...

    def describe(self) -> str: ...
