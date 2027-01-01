from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field

from qa.models import Finding, FindingKind, NotTested
from qa.runner import CommandResult, CommandRunner


class ScannerSpec(BaseModel):
    name: str
    kind: FindingKind
    binary: str
    argv: list[str]
    ok_exit_codes: list[int] = Field(default_factory=lambda: [0, 1])
    env: dict[str, str] = Field(default_factory=dict)
    source: str = ''


class ScanOutput(BaseModel):
    scanner: str
    findings: list[Finding] = Field(default_factory=list)
    not_tested: list[NotTested] = Field(default_factory=list)
    command: CommandResult | None = None
    secret_strings: list[str] = Field(default_factory=list, exclude=True, repr=False)


@runtime_checkable
class ScannerRunner(Protocol):
    def __call__(
        self,
        spec: ScannerSpec,
        project_dir: Path,
        runner: CommandRunner,
        out_dir: Path,
        timeout_s: int,
    ) -> ScanOutput: ...
