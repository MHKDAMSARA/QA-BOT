"""Contract for language adapters.

An adapter knows how to run the tests of ONE programming language and how
to read the results. It never decides anything: it runs a command through
the given ``CommandRunner`` and turns the output files into models.

Rules:

* Start project commands only through ``runner.run(...)``.
* Write output files only into ``out_dir`` (the runner makes it writable).
* The project directory is read-only. Do not write into it.
* If something could not be measured (for example: no coverage tool), do
  not guess. Add a ``NotTested`` entry with a simple reason.
* ``test_id`` values must be stable between runs and must be usable in
  ``rerun()`` to run exactly that test again.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field

from qa.models import CoverageFile, NotTested, TestResult, TestsConfig
from qa.runner import CommandResult, CommandRunner


class TestRunOutput(BaseModel):
    __test__ = False

    results: list[TestResult] = Field(default_factory=list)
    coverage: list[CoverageFile] = Field(default_factory=list)
    not_tested: list[NotTested] = Field(default_factory=list)
    command: CommandResult | None = None  # the test command, for the audit log


@runtime_checkable
class LanguageAdapter(Protocol):
    name: str  # the value of ``project.language`` in qa.toml

    def detect(self, project_dir: Path) -> bool:
        """True if this adapter can test the project in ``project_dir``."""
        ...

    def run_tests(
        self,
        project_dir: Path,
        runner: CommandRunner,
        out_dir: Path,
        config: TestsConfig,
    ) -> TestRunOutput:
        """Run the whole test suite once, with coverage if possible."""
        ...

    def rerun(
        self,
        project_dir: Path,
        runner: CommandRunner,
        out_dir: Path,
        test_ids: list[str],
        config: TestsConfig,
    ) -> list[TestResult]:
        """Run only ``test_ids``, each one alone, once. No coverage.

        Returns one ``TestResult`` per test ID that was run. The pipeline
        calls this several times to tell a real failure from a flaky test.
        """
        ...
