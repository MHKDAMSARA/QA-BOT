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
    command: CommandResult | None = None


@runtime_checkable
class LanguageAdapter(Protocol):
    name: str

    def detect(self, project_dir: Path) -> bool: ...

    def run_tests(
        self,
        project_dir: Path,
        runner: CommandRunner,
        out_dir: Path,
        config: TestsConfig,
    ) -> TestRunOutput: ...

    def rerun(
        self,
        project_dir: Path,
        runner: CommandRunner,
        out_dir: Path,
        test_ids: list[str],
        config: TestsConfig,
    ) -> list[TestResult]: ...
