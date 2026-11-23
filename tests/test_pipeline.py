"""Tests for qa.pipeline with fake adapter and scanner pieces.

The checkout, the store and the reports are the real ones.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from pathlib import Path

import pytest

from qa.adapters.base import TestRunOutput
from qa.models import (
    Finding,
    FindingKind,
    NotTested,
    ProofLevel,
    RunStatus,
    SandboxLevel,
    TestOutcome,
    TestResult,
    TestsConfig,
)
from qa.paths import QaPaths
from qa.pipeline import RERUN_AREA, SELF_CHECK_AREA, Parts, PipelineResult, RunMask, run_pipeline
from qa.redact import MASK_TEXT
from qa.runner import CommandResult, CommandRunner
from qa.scanners import ScanOutput
from qa.selfcheck import SelfCheckResult
from qa.store import Store
from tests.test_checkout import make_repo

SECRET = "tok_live_9f8e7d6c5b4a3210"
QA_TOML = '[project]\nname = "demo"\n[tests]\nrerun_failed = {rerun}\n[scanners]\nenabled = []\n[sandbox]\nbackend = "{backend}"\n'


def dump_store(path: Path) -> str:
    """Every row of every table of the SQLite file, as text."""
    conn = sqlite3.connect(path)
    try:
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        rows = [repr(row) for table in tables for row in conn.execute(f'SELECT * FROM "{table}"')]
    finally:
        conn.close()
    return "\n".join(rows)


def _result(name: str, outcome: TestOutcome, exception_type: str = "", message: str = "") -> TestResult:
    return TestResult(
        test_id=f"tests/test_a.py::{name}", outcome=outcome, exception_type=exception_type, message=message
    )


def _failed(name: str, exception_type: str = "AssertionError", message: str = "assert 1 == 2") -> TestResult:
    return _result(name, TestOutcome.FAILED, exception_type, message)


class FakeAdapter:
    """Gives fixed test results. ``reruns`` holds the results of each rerun round per test."""

    name = "python"

    def __init__(
        self,
        results: Sequence[TestResult] = (),
        reruns: dict[str, list[TestResult]] | None = None,
        not_tested: Sequence[NotTested] = (),
        error: Exception | None = None,
    ) -> None:
        self.results = list(results)
        self.reruns = reruns or {}
        self.not_tested = list(not_tested)
        self.error = error
        self.rerun_rounds = 0
        self.seen_files: list[str] | None = None  # None: run_tests was never called

    def detect(self, project_dir: Path) -> bool:
        return True

    def run_tests(self, project_dir: Path, runner: CommandRunner, out_dir: Path, config: TestsConfig) -> TestRunOutput:
        self.seen_files = sorted(p.name for p in project_dir.iterdir())
        if self.error is not None:
            raise self.error
        return TestRunOutput(results=self.results, not_tested=self.not_tested)

    def rerun(
        self, project_dir: Path, runner: CommandRunner, out_dir: Path, test_ids: list[str], config: TestsConfig
    ) -> list[TestResult]:
        round_number = self.rerun_rounds
        self.rerun_rounds += 1
        return [self.reruns[test_id][round_number] for test_id in test_ids]


class FakeSandboxRunner:
    """Looks like a real sandbox (level basic). No command may be started."""

    level = SandboxLevel.BASIC

    def run(self, argv: Sequence[str], **kwargs: object) -> CommandResult:
        raise AssertionError("no command expected")

    def describe(self) -> str:
        return "sandbox: basic (fake)"


def _parts(adapter: FakeAdapter, outputs: Sequence[ScanOutput] = (), **other: object) -> Parts:
    return Parts(get_adapter=lambda name: adapter, run_scanners=lambda *args: list(outputs), **other)  # type: ignore[arg-type]


@pytest.fixture
def paths(tmp_path: Path) -> QaPaths:
    return QaPaths(home=tmp_path / "home")


def _project(tmp_path: Path, rerun: int = 2, backend: str = "none") -> Path:
    project = tmp_path / "project"
    make_repo(project, {"qa.toml": QA_TOML.format(rerun=rerun, backend=backend), "a.txt": "a\n"})
    (project / ".env").write_text("PASSWORD=local\n", encoding="utf-8")
    return project


def _findings(paths: QaPaths, run_id: int) -> dict[str, tuple[FindingKind, ProofLevel]]:
    with Store.open(paths.store) as store:
        return {f.rule_id.split("::")[-1]: (f.kind, f.proof_level) for f in store.findings_for_run(run_id)}


def _run(project: Path, paths: QaPaths, adapter: FakeAdapter, outputs: Sequence[ScanOutput] = ()) -> PipelineResult:
    return run_pipeline(project, paths, parts=_parts(adapter, outputs))


def test_only_a_failure_that_repeats_in_every_rerun_is_reproduced(tmp_path: Path, paths: QaPaths) -> None:
    no_run = _result("t_norun", TestOutcome.ERROR, "", "The test program was not found.")
    adapter = FakeAdapter(
        results=[
            _result("t_ok", TestOutcome.PASSED),
            _failed("t_same"),
            _failed("t_flaky"),
            _failed("t_norun"),
            _failed("t_other"),
            _failed("t_notype", exception_type=""),
        ],
        reruns={
            "tests/test_a.py::t_same": [_failed("t_same"), _failed("t_same")],
            "tests/test_a.py::t_flaky": [_failed("t_flaky"), _result("t_flaky", TestOutcome.PASSED)],
            "tests/test_a.py::t_norun": [no_run, no_run],
            "tests/test_a.py::t_other": [_failed("t_other"), _failed("t_other", "ValueError")],
            "tests/test_a.py::t_notype": [_failed("t_notype", ""), _failed("t_notype", "")],
        },
    )

    result = _run(_project(tmp_path), paths, adapter)

    assert (result.status, result.exit_code) == (RunStatus.FINISHED, 1)
    assert result.run_id is not None
    assert adapter.rerun_rounds == 2
    assert _findings(paths, result.run_id) == {
        "t_same": (FindingKind.TEST_FAILURE, ProofLevel.REPRODUCED),
        "t_flaky": (FindingKind.FLAKY_TEST, ProofLevel.TOOL_REPORTED),
        "t_norun": (FindingKind.TEST_FAILURE, ProofLevel.TOOL_REPORTED),
        "t_other": (FindingKind.TEST_FAILURE, ProofLevel.TOOL_REPORTED),
        "t_notype": (FindingKind.TEST_FAILURE, ProofLevel.TOOL_REPORTED),
    }
    with Store.open(paths.store) as store:
        outcomes = {r.test_id.split("::")[-1]: r.outcome for r in store.test_results_for_run(result.run_id)}
        not_tested = {item.area: item.reason for item in store.build_report(result.run_id).not_tested}
    assert outcomes["t_flaky"] is TestOutcome.FLAKY
    assert outcomes["t_same"] is TestOutcome.FAILED
    assert outcomes["t_ok"] is TestOutcome.PASSED
    # One failed test could not be run again. The report says so, and why.
    assert "could not be run again alone: 1." in not_tested[RERUN_AREA]
    assert "The test program was not found." in not_tested[RERUN_AREA]
    # Backend "none": the self-checks cannot run, and the report says so.
    assert SELF_CHECK_AREA in not_tested


def test_tests_run_in_a_clean_copy_that_is_removed_afterwards(tmp_path: Path, paths: QaPaths) -> None:
    adapter = FakeAdapter(results=[_result("t_ok", TestOutcome.PASSED)])

    result = _run(_project(tmp_path), paths, adapter)

    assert result.exit_code == 0
    assert adapter.seen_files == ["a.txt", "qa.toml"]  # no .env, no .git
    assert list(paths.work.iterdir()) == []
    assert len(list(paths.out.iterdir())) == 1
    assert result.markdown_path is not None and result.markdown_path.is_file()
    assert result.html_path is not None and result.html_path.is_file()


def test_without_reruns_a_failure_stays_tool_reported(tmp_path: Path, paths: QaPaths) -> None:
    adapter = FakeAdapter(results=[_failed("t_same")])

    result = _run(_project(tmp_path, rerun=0), paths, adapter)

    assert result.run_id is not None
    assert adapter.rerun_rounds == 0
    assert _findings(paths, result.run_id) == {"t_same": (FindingKind.TEST_FAILURE, ProofLevel.TOOL_REPORTED)}
    with Store.open(paths.store) as store:
        assert RERUN_AREA not in {item.area for item in store.build_report(result.run_id).not_tested}


def test_secret_text_is_masked_before_it_is_stored(tmp_path: Path, paths: QaPaths) -> None:
    sast = Finding(
        fingerprint="sast-1",
        kind=FindingKind.SAST,
        tool="opengrep",
        rule_id="hardcoded-token",
        path="a.txt",
        message=f"Hardcoded token {SECRET}.",
        snippet=f'token = "{SECRET}"',
    )
    outputs = [
        ScanOutput(scanner="betterleaks", secret_strings=[SECRET]),
        ScanOutput(scanner="opengrep", findings=[sast], not_tested=[NotTested(area="sast scan", reason=f"saw {SECRET}")]),
    ]
    test_id = f"tests/test_a.py::t_param[{SECRET}]"
    failed = TestResult(
        test_id=test_id, outcome=TestOutcome.FAILED, exception_type="AssertionError", message=f"assert '{SECRET}' == 'x'"
    )
    adapter = FakeAdapter(
        results=[failed],
        reruns={test_id: [failed, failed]},
        not_tested=[NotTested(area="coverage", reason=f"No coverage near {SECRET}.")],
    )

    result = _run(_project(tmp_path), paths, adapter, outputs)

    assert result.run_id is not None
    dump = dump_store(paths.store)
    assert SECRET not in dump
    assert f"assert '{MASK_TEXT}' == 'x'" in dump  # the text is masked, not dropped
    for report_file in paths.reports.iterdir():
        assert SECRET not in report_file.read_text(encoding="utf-8")
    assert SECRET not in result.summary


def test_cut_parts_of_a_secret_are_masked_too() -> None:
    mask = RunMask([SECRET])
    start, end = SECRET[:10], SECRET[-8:]

    # pytest shortens a long value to "start...end".
    assert mask.mask(f"assert '{start}...{end}' == 'x'") == f"assert '{MASK_TEXT}...{MASK_TEXT}' == 'x'"
    # A tool cut the text in the middle of the secret.
    assert mask.mask(f"value was {start}") == f"value was {MASK_TEXT}"
    assert mask.mask(f"{end} was the end") == f"{MASK_TEXT} was the end"
    # A part that is not next to a cut is normal text and stays.
    assert mask.mask(f"the word {start} stays here") == f"the word {start} stays here"
    # IDs and paths: only a whole secret is masked.
    assert mask.mask_name(f"{end}/test_a.py::t[{SECRET}]") == f"{end}/test_a.py::t[{MASK_TEXT}]"
    assert SECRET not in repr(mask)


def test_incomplete_results_do_not_resolve_old_findings(tmp_path: Path, paths: QaPaths) -> None:
    project = _project(tmp_path)
    sast = Finding(fingerprint="sast-1", kind=FindingKind.SAST, tool="opengrep", rule_id="rule", path="a.txt")
    reruns = {"tests/test_a.py::t_same": [_failed("t_same"), _failed("t_same")]}
    first = _run(project, paths, FakeAdapter([_failed("t_same")], reruns), [ScanOutput(scanner="opengrep", findings=[sast])])
    assert first.counts is not None and first.counts.findings_new == 2

    # Run 2: the tests and the scanner could not run at all.
    broken_tests = FakeAdapter(not_tested=[NotTested(area="tests", reason="The test program was not found.")])
    broken_scan = ScanOutput(scanner="opengrep", not_tested=[NotTested(area="sast scan", reason="not installed")])
    second = _run(project, paths, broken_tests, [broken_scan])

    assert second.exit_code == 0
    assert second.counts is not None and second.run_id is not None
    assert (second.counts.findings_new, second.counts.findings_known, second.counts.findings_resolved) == (0, 2, 0)
    assert _findings(paths, second.run_id)["t_same"] == (FindingKind.TEST_FAILURE, ProofLevel.REPRODUCED)

    # Run 3: everything ran and found nothing. Now the old findings are resolved.
    third = _run(project, paths, FakeAdapter([_result("t_same", TestOutcome.PASSED)]), [ScanOutput(scanner="opengrep")])

    assert third.counts is not None
    assert (third.counts.findings_known, third.counts.findings_resolved) == (0, 2)


def test_failed_self_check_on_a_real_sandbox_stops_the_run(tmp_path: Path, paths: QaPaths) -> None:
    adapter = FakeAdapter(results=[_result("t_ok", TestOutcome.PASSED)])
    checks = [
        SelfCheckResult("no network", False, "the sandbox reached the internet"),
        SelfCheckResult("host secret not readable", True, "ok"),
    ]
    parts = _parts(adapter, make_runner=lambda config: FakeSandboxRunner(), self_checks=lambda runner, folder: checks)

    result = run_pipeline(_project(tmp_path), paths, parts=parts)

    assert (result.status, result.exit_code, result.run_id) == (RunStatus.FAILED, 2, None)
    assert "no network" in result.message
    assert adapter.seen_files is None  # no test was started
    with Store.open(paths.store) as store:
        assert store.last_run("demo", finished_only=False) is None
        assert [entry.action for entry in store.audit_entries()][-1] == "run.stop"
    assert list(paths.work.iterdir()) == []


def test_passed_self_checks_on_a_real_sandbox_add_no_note(tmp_path: Path, paths: QaPaths) -> None:
    adapter = FakeAdapter(results=[_result("t_ok", TestOutcome.PASSED)])
    checks = [SelfCheckResult("no network", True, "ok"), SelfCheckResult("host secret not readable", True, "ok")]
    parts = _parts(adapter, make_runner=lambda config: FakeSandboxRunner(), self_checks=lambda runner, folder: checks)

    result = run_pipeline(_project(tmp_path), paths, parts=parts)

    assert (result.exit_code, result.run_id) == (0, 1)
    with Store.open(paths.store) as store:
        report = store.build_report(1)
    assert report.run.sandbox_level is SandboxLevel.BASIC
    assert report.not_tested == []


def test_missing_sandbox_stops_the_run_and_does_not_fall_back(tmp_path: Path, paths: QaPaths) -> None:
    # Backend "podman" with no image: the real make_runner refuses on every machine.
    adapter = FakeAdapter(results=[_result("t_ok", TestOutcome.PASSED)])

    result = _run(_project(tmp_path, backend="podman"), paths, adapter)

    assert (result.status, result.exit_code, result.run_id) == (RunStatus.FAILED, 2, None)
    assert "podman" in result.message or "sandbox image" in result.message
    assert adapter.seen_files is None


def test_error_after_the_start_ends_the_run_as_failed(tmp_path: Path, paths: QaPaths) -> None:
    adapter = FakeAdapter(error=RuntimeError(f"boom {SECRET}"))
    outputs = [ScanOutput(scanner="betterleaks", secret_strings=[SECRET])]

    result = _run(_project(tmp_path), paths, adapter, outputs)  # must not raise

    assert (result.status, result.exit_code, result.run_id) == (RunStatus.FAILED, 2, 1)
    assert "RuntimeError" in result.message and SECRET not in result.message
    with Store.open(paths.store) as store:
        assert store.get_run(1).status is RunStatus.FAILED
        error = [entry for entry in store.audit_entries() if entry.action == "run.error"][0]
    assert error.detail["error"] == "RuntimeError"
    assert error.detail["message"] == f"boom {MASK_TEXT}"
    assert SECRET not in dump_store(paths.store)
    assert list(paths.work.iterdir()) == []


def test_expected_problems_give_one_sentence_and_exit_code_2(tmp_path: Path, paths: QaPaths) -> None:
    project = _project(tmp_path)
    adapter = FakeAdapter()
    empty = tmp_path / "empty"
    empty.mkdir()
    no_git = tmp_path / "no_git"
    no_git.mkdir()
    (no_git / "qa.toml").write_text(QA_TOML.format(rerun=0, backend="none"), encoding="utf-8")

    no_config = _run(empty, paths, adapter)
    not_a_repo = _run(no_git, paths, adapter)
    bad_commit = run_pipeline(project, paths, commit="no-such-commit", parts=_parts(adapter))
    bad_trigger = run_pipeline(project, paths, trigger="weekly", parts=_parts(adapter))

    assert [r.exit_code for r in (no_config, not_a_repo, bad_commit, bad_trigger)] == [2, 2, 2, 2]
    assert "qa.toml" in no_config.message
    assert "not a git repository" in not_a_repo.message
    assert "commit was not found" in bad_commit.message
    assert "trigger" in bad_trigger.message
    assert adapter.seen_files is None
