"""The mutation step: find code that the tests run but do not check.

PLAN.md, section 7, Phase 5, "First, with no LLM, on any profile".

How it works, for one run:

1. The tests must be green. With failing tests the step says nothing.
2. The tests are run once more, in the fast way of this step, on the
   code as it is. This checks the step itself and gives the time limit
   for one try.
3. The step lists every small change (qa.mutants) in the lines that the
   tests run. Lines that no test runs are a coverage gap, not this.
4. It tries the changes one at a time, in the clean copy of the commit:
   write the changed file, run the tests, put the file back. First the
   gaps that are known from the run before, so a new test shows up fast.
   Then the others, in an order that is new every run.
5. A change that makes a test fail (or hang) is "killed": good. A change
   that all tests survive is tried once more. If they pass again, it is a
   "reproduced" gap in the tests, and goes to the review list.

It stops at its time limit. What was not tried waits for another night.

Safety: a changed file is run like your tests, with the same runner.
The file is always put back, also after an error. Nothing is written
outside the clean copy and the output folder of the run. Without the
container sandbox the step is as isolated as your tests are: not at all.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from qa import mutants
from qa.adapters.python_pytest import DEFAULT_COMMAND
from qa.coverage_xml import covered_lines
from qa.fingerprint import mutant_fingerprint
from qa.models import Finding, FindingKind, MutationConfig, NotTested, ProofLevel, Severity, TestsConfig
from qa.runner import EXIT_NOT_FOUND, EXIT_TIMEOUT, CommandRunner, RunnerError
from qa.safe_text import one_line

AREA = "mutation step"
TOOL = "mutation"
MIN_TIMEOUT_S = 20
MAX_TIMEOUT_S = 900
KILLED, SURVIVED, TIMEOUT, ERROR = "killed", "survived", "timeout", "error"
_TEST_FOLDERS = frozenset({"tests", "test", "testing"})


@dataclass
class MutationStage:
    findings: list[Finding] = field(default_factory=list)
    not_tested: list[NotTested] = field(default_factory=list)
    tried: set[str] = field(default_factory=set)  # the changes that were tried in this run (by ID)
    # Every change that is possible now (by ID). None: the step did not get that far.
    possible: set[str] | None = None
    detail: dict[str, Any] = field(default_factory=dict)  # numbers for the audit log


@dataclass(frozen=True)
class _Candidate:
    path: str  # relative to the project, forward slashes
    source: str
    point: mutants.Point
    fingerprint: str


class _Skip(Exception):
    """The step cannot run. The text is the reason for "not tested"."""


def is_test_file(path: str) -> bool:
    """Test code is never changed: the step is about the code that the tests check."""
    parts = path.split("/")
    name = parts[-1]
    return (
        any(part in _TEST_FOLDERS for part in parts[:-1])
        or name.startswith("test_")
        or name.endswith("_test.py")
        or name == "conftest.py"
    )


def _candidates(work_dir: Path, lines: dict[str, set[int]], prefixes: Sequence[str]) -> tuple[list[_Candidate], int]:
    """Every possible change in lines that the tests run. Also: how many files could not be read."""
    root = work_dir.resolve()
    wanted = [prefix.replace("\\", "/").lstrip("./") for prefix in prefixes if prefix.strip()]
    found: list[_Candidate] = []
    unread = 0
    for path in sorted(lines):
        if not path.endswith(".py") or is_test_file(path) or (wanted and not any(path.startswith(p) for p in wanted)):
            continue
        target = (root / path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            continue
        try:
            source = target.read_bytes().decode("utf-8")
            all_points = mutants.points(source)
        except (OSError, UnicodeDecodeError, mutants.MutantError):
            unread += 1
            continue
        counts: dict[tuple[str, str, str, str], int] = {}
        for point in all_points:
            key = (point.function, point.operator, point.before, point.after)
            occurrence = counts.get(key, 0)
            counts[key] = occurrence + 1
            if point.line in lines[path]:
                fingerprint = mutant_fingerprint(path, point.function, point.operator, point.before, point.after, occurrence)
                found.append(_Candidate(path, source, point, fingerprint))
    return found, unread


def _ordered(candidates: list[_Candidate], known: Collection[str], seed: str) -> list[_Candidate]:
    """Known gaps first. Then the rest, in an order that changes with ``seed``."""

    def mixed(candidate: _Candidate) -> str:
        return hashlib.sha256(f"{seed}\x1f{candidate.fingerprint}".encode()).hexdigest()

    first = [candidate for candidate in candidates if candidate.fingerprint in known]
    rest = sorted((candidate for candidate in candidates if candidate.fingerprint not in known), key=mixed)
    return first + rest


def _drop_cache(target: Path) -> None:
    """Remove the compiled copies of one file. An old copy could be run in place of the changed file."""
    try:
        for cached in (target.parent / "__pycache__").glob(f"{target.stem}.*.pyc"):
            cached.unlink(missing_ok=True)
    except OSError:
        pass


class _Trier:
    def __init__(self, runner: CommandRunner, tests: TestsConfig, work_dir: Path, out_dir: Path) -> None:
        self._runner = runner
        self._work_dir = work_dir
        self._out_dir = out_dir
        self._command = [
            *(tests.command or DEFAULT_COMMAND),
            "-x",  # stop at the first failing test: one is enough
            "-q",
            "-p",
            "no:cacheprovider",
            f"--rootdir={work_dir}",
        ]
        self._env = {"PYTHONDONTWRITEBYTECODE": "1", "COVERAGE_FILE": str(out_dir / "mutation.coverage")}
        self.timeout_s = MIN_TIMEOUT_S

    def run_tests(self) -> str:
        result = self._runner.run(
            self._command, cwd=self._work_dir, writable_dirs=[self._out_dir], timeout_s=self.timeout_s, env=self._env
        )
        if result.exit_code == EXIT_NOT_FOUND:
            raise _Skip("The test program was not found.")
        if result.timed_out or result.exit_code == EXIT_TIMEOUT:
            return TIMEOUT
        if result.exit_code == 0:
            return SURVIVED
        # 1: a test failed. 2: the tests could not even be loaded (the change broke an import).
        return KILLED if result.exit_code in (1, 2) else ERROR

    def baseline(self, clock: Callable[[], float]) -> None:
        """Run the tests on the code as it is. They must pass. Sets the time limit for one try."""
        self.timeout_s = MAX_TIMEOUT_S
        start = clock()
        outcome = self.run_tests()
        seconds = clock() - start
        if outcome != SURVIVED:
            raise _Skip("The tests do not pass in the fast way that the mutation step runs them. So no change was tried.")
        self.timeout_s = int(min(MAX_TIMEOUT_S, max(MIN_TIMEOUT_S, seconds * 3 + 10)))

    def try_change(self, candidate: _Candidate) -> str:
        target = self._work_dir / candidate.path
        original = target.read_bytes()
        try:
            changed = mutants.apply(candidate.source, candidate.point)
            _drop_cache(target)
            target.write_text(changed, encoding="utf-8", newline="\n")
            return self.run_tests()
        except mutants.MutantError:
            return ERROR
        finally:
            target.write_bytes(original)  # the file is always put back
            _drop_cache(target)


def _finding(candidate: _Candidate, reproduced: bool) -> Finding:
    point = candidate.point
    where = f"the function {point.function}" if point.function else "the code outside every function"
    lines = candidate.source.splitlines()
    snippet = lines[point.line - 1].strip() if 0 < point.line <= len(lines) else ""
    return Finding(
        fingerprint=candidate.fingerprint,
        kind=FindingKind.MUTANT,
        tool=TOOL,
        rule_id=f"mutant.{point.operator}",
        severity=Severity.LOW,
        path=candidate.path,
        line=point.line,
        message=f"All tests still pass when {point.words} in {one_line(where, 120)}. So no test checks this.",
        snippet=one_line(snippet, 200) or None,
        proof_level=ProofLevel.REPRODUCED if reproduced else ProofLevel.TOOL_REPORTED,
    )


def run_mutation_stage(
    config: MutationConfig,
    tests: TestsConfig,
    language: str,
    runner: CommandRunner,
    work_dir: Path,
    out_dir: Path,
    coverage_file: Path,
    tests_green: bool,
    seed: str,
    known: Collection[str] = (),
    clock: Callable[[], float] = time.monotonic,
) -> MutationStage:
    """Try small changes within the time limit. Never raises: a problem becomes a "not tested" line."""
    stage = MutationStage(detail={"possible": 0, "tried": 0, "killed": 0, "survived": 0, "timeout": 0, "error": 0})
    deadline = clock() + config.minutes * 60
    try:
        if language != "python":
            raise _Skip("The mutation step knows only Python projects.")
        if not tests_green:
            raise _Skip("The tests are not all green. The mutation step only makes sense when they are.")
        try:
            lines = covered_lines(coverage_file, work_dir)
        except ValueError:
            raise _Skip("There are no coverage numbers of this run. The step needs them to know which lines the tests run.") from None
        candidates, unread = _candidates(work_dir, lines, config.paths)
        stage.possible = {candidate.fingerprint for candidate in candidates}
        stage.detail["possible"] = len(candidates)
        if unread:
            stage.not_tested.append(NotTested(area=AREA, reason=f"{unread} file(s) could not be read as Python code."))
        if not candidates:
            return stage
        trier = _Trier(runner, tests, work_dir, out_dir)
        try:
            trier.baseline(clock)
            for candidate in _ordered(candidates, known, seed)[: config.max_mutants]:
                if clock() >= deadline:
                    break
                outcome = trier.try_change(candidate)
                stage.tried.add(candidate.fingerprint)
                stage.detail[outcome] += 1
                if outcome == SURVIVED:
                    # Once more: only a change that survives twice is a "reproduced" gap.
                    stage.findings.append(_finding(candidate, reproduced=trier.try_change(candidate) == SURVIVED))
        except RunnerError:
            raise _Skip("The runner for the tests could not be used.") from None
        except OSError:
            raise _Skip("A file of the clean copy could not be changed.") from None
        stage.detail["tried"] = len(stage.tried)
        left = len(candidates) - len(stage.tried)
        if left > 0:
            stage.not_tested.append(
                NotTested(
                    area=AREA,
                    reason=f"{len(stage.tried)} of {len(candidates)} possible changes were tried in this run. "
                    "The others wait for another run.",
                )
            )
    except _Skip as skip:
        stage.not_tested.append(NotTested(area=AREA, reason=str(skip)))
    stage.detail["tried"] = len(stage.tried)
    return stage
