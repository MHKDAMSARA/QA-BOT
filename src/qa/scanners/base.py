"""Contract for security scanners.

A scanner is an external program that writes a SARIF file. The tool only
starts it (through a ``CommandRunner``) and imports the result. The scanner
finds; the tool stores and compares.

Rules (PLAN.md, section 9):

* Cloud features, telemetry and update checks are OFF in every default
  command.
* A scanner that is not installed is not an error. It becomes a
  ``NotTested`` entry: the report must say what was not checked.
* A secret is never stored. For a secret scanner, findings have
  ``snippet=None``, and the secret text is returned only in
  ``ScanOutput.secret_strings`` (kept in memory, used to mask other text).
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field

from qa.models import Finding, FindingKind, NotTested
from qa.runner import CommandResult, CommandRunner


class ScannerSpec(BaseModel):
    """How to start one scanner."""

    name: str  # for example "opengrep"
    kind: FindingKind  # SAST, DEPENDENCY or SECRET
    binary: str  # program name looked up on PATH
    # Command line. Placeholders: "{src}" = project directory,
    # "{out}" = path of the SARIF file to write.
    argv: list[str]
    # Exit codes that mean "ran fine" (many scanners exit 1 when they find something).
    ok_exit_codes: list[int] = Field(default_factory=lambda: [0, 1])
    # Extra environment variables. The scanner gets nothing else from your environment.
    env: dict[str, str] = Field(default_factory=dict)
    # Where the default command line was checked, for the person who updates it.
    source: str = ""


class ScanOutput(BaseModel):
    scanner: str
    findings: list[Finding] = Field(default_factory=list)
    not_tested: list[NotTested] = Field(default_factory=list)
    command: CommandResult | None = None
    # Secret text found by a secret scanner. NEVER stored, logged or printed.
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
    ) -> ScanOutput:
        """Run one scanner and import its SARIF file."""
        ...
