"""The pipeline: fixed stages in code. No model decides anything here.

    config -> runner -> clean copy -> self-checks -> scanners -> tests
           -> rerun failed tests -> mask secrets -> store -> report

Exit codes: 0 = finished, nothing new. 1 = finished, new findings.
2 = the pipeline itself failed.
"""

from __future__ import annotations

import os
import shutil
import stat
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import qa
from qa.adapters import get_adapter
from qa.adapters.base import LanguageAdapter
from qa.checkout import CheckoutError, clean_checkout
from qa.config import ConfigError, load_config
from qa.fingerprint import flaky_test_fingerprint, test_failure_fingerprint
from qa.models import (
    Finding,
    FindingKind,
    NotTested,
    ProofLevel,
    QaConfig,
    RunReport,
    RunStatus,
    SandboxLevel,
    Severity,
    TestOutcome,
    TestResult,
)
from qa.paths import QaPaths
from qa.redact import SecretMask
from qa.report import write_reports
from qa.runner import CommandResult, CommandRunner, RunnerError
from qa.sandbox import make_runner
from qa.scanners import ScanOutput, get_spec, run_all
from qa.selfcheck import run_self_checks
from qa.store import Store, StoreError

EXIT_CLEAN = 0
EXIT_NEW_FINDINGS = 1
EXIT_PIPELINE_FAILED = 2

_TEST_KINDS = (FindingKind.TEST_FAILURE, FindingKind.FLAKY_TEST)
_BAD = (TestOutcome.FAILED, TestOutcome.ERROR)


@dataclass
class PipelineResult:
    exit_code: int
    message: str = ""
    run_id: int | None = None
    report: RunReport | None = None
    report_md: Path | None = None
    report_html: Path | None = None


def _remove_tree(path: Path) -> None:
    def make_writable(func: object, target: str, _exc: object) -> None:
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)  # type: ignore[operator]
        except OSError:
            pass

    shutil.rmtree(path, onexc=make_writable)


def _command_info(command: CommandResult | None) -> dict[str, object]:
    """What the audit log may know about a command. Never its output."""
    if command is None:
        return {}
    return {
        "program": Path(command.argv[0]).name if command.argv else "",
        "exit_code": command.exit_code,
        "seconds": round(command.duration_s, 1),
        "timed_out": command.timed_out,
    }


def classify_reruns(first: TestResult, reruns: list[TestResult]) -> tuple[TestOutcome, ProofLevel, bool]:
    """Decide what a failed test is after its reruns.

    Returns (outcome, proof level, rerun_was_unclear).

    * Passed in at least one rerun -> FLAKY.
    * Failed in every rerun with the same, known kind of error -> REPRODUCED.
    * Everything else stays "reported by a tool". A rerun that could not
      run must never count as a reproduction.
    """
    if not reruns:
        return first.outcome, ProofLevel.TOOL_REPORTED, False
    if any(r.outcome is TestOutcome.PASSED for r in reruns):
        return TestOutcome.FLAKY, ProofLevel.TOOL_REPORTED, False
    same = all(
        r.outcome in _BAD and r.exception_type and r.exception_type == first.exception_type for r in reruns
    )
    if same:
        return first.outcome, ProofLevel.REPRODUCED, False
    return first.outcome, ProofLevel.TOOL_REPORTED, True


def _test_finding(result: TestResult, proof: ProofLevel) -> Finding:
    path = result.top_frame.rsplit(":", 1)[0] if result.top_frame else result.test_id.split("::", 1)[0]
    if result.outcome is TestOutcome.FLAKY:
        return Finding(
            fingerprint=flaky_test_fingerprint(result.test_id), kind=FindingKind.FLAKY_TEST, tool="tests",
            rule_id=result.test_id, severity=Severity.LOW, path=path,
            message="This test failed, then passed when it was run again alone.", proof_level=proof,
        )
    text = f"{result.exception_type}: {result.message}" if result.exception_type else result.message
    return Finding(
        fingerprint=test_failure_fingerprint(result.test_id, result.exception_type, result.top_frame),
        kind=FindingKind.TEST_FAILURE, tool="tests", rule_id=result.test_id, severity=Severity.HIGH,
        path=path, message=text, proof_level=proof,
    )


def _run_tests(
    adapter: LanguageAdapter, config: QaConfig, src: Path, runner: CommandRunner, out_dir: Path
) -> tuple[list[TestResult], list, list[Finding], list[NotTested], CommandResult | None]:
    output = adapter.run_tests(src, runner, out_dir, config.tests)
    not_tested = list(output.not_tested)
    results = {r.test_id: r for r in output.results}
    failed = [r for r in output.results if r.outcome in _BAD]
    reruns: dict[str, list[TestResult]] = {r.test_id: [] for r in failed}
    for _ in range(max(0, config.tests.rerun_failed) if failed else 0):
        for again in adapter.rerun(src, runner, out_dir, [r.test_id for r in failed], config.tests):
            reruns.setdefault(again.test_id, []).append(again)

    findings: list[Finding] = []
    unclear = 0
    for first in failed:
        outcome, proof, was_unclear = classify_reruns(first, reruns[first.test_id])
        unclear += was_unclear
        final = first.model_copy(update={"outcome": outcome})
        results[first.test_id] = final
        findings.append(_test_finding(final, proof))
    if failed and config.tests.rerun_failed <= 0:
        not_tested.append(NotTested(area="rerun", reason="rerun_failed is 0 in qa.toml. Failed tests were not run again."))
    if unclear:
        not_tested.append(NotTested(
            area="rerun",
            reason=f"{unclear} failed test(s) gave a different result when run again. They are not marked as reproduced.",
        ))
    return list(results.values()), list(output.coverage), findings, not_tested, output.command


def _carry_forward(
    store: Store, project: str, scans: list[ScanOutput], tests_incomplete: bool, fresh: list[Finding],
    config: QaConfig,
) -> list[Finding]:
    """Keep old findings of a check that could not run this time.

    Without this, a scanner that is missing today would make its old
    findings look "no longer seen".
    """
    previous = store.last_run(project)
    if previous is None:
        return []
    skipped_tools = {s.scanner for s in scans if s.not_tested}
    have = {f.fingerprint for f in fresh}
    kept: list[Finding] = []
    for old in store.findings_for_run(previous.id):
        from_tests = old.kind in _TEST_KINDS
        if old.fingerprint in have:
            continue
        if (from_tests and tests_incomplete) or (not from_tests and old.tool in skipped_tools):
            kept.append(Finding(**old.model_dump(include=set(Finding.model_fields))))
    return kept


def run_pipeline(
    project_dir: Path, paths: QaPaths, *, commit: str = "HEAD", trigger: str = "manual"
) -> PipelineResult:
    project_dir = project_dir.resolve()
    try:
        config = load_config(project_dir)
        runner = make_runner(config.sandbox)
        adapter = get_adapter(config.project.language)
        for name in config.scanners.enabled:
            get_spec(name, config.scanners.commands)
        paths.ensure()
        store = Store.open(paths.store)
    except (ConfigError, RunnerError, StoreError, OSError) as exc:
        return PipelineResult(exit_code=EXIT_PIPELINE_FAILED, message=str(exc))
    except KeyError as exc:
        return PipelineResult(exit_code=EXIT_PIPELINE_FAILED, message=str(exc.args[0]))

    name = f"run-{datetime.now(UTC):%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}"
    src, out_dir = paths.work / name, paths.out / name
    run_id: int | None = None
    try:
        with store:
            try:
                out_dir.mkdir(parents=True)
                sha = clean_checkout(project_dir, commit, src)
            except (CheckoutError, OSError) as exc:
                store.audit("qa", "run.refused", {"reason": type(exc).__name__})
                return PipelineResult(exit_code=EXIT_PIPELINE_FAILED, message=str(exc))

            project = config.project.name
            not_tested: list[NotTested] = []
            checks = run_self_checks(runner, out_dir)
            store.audit("qa", "selfcheck", {"results": [{"name": c.name, "passed": c.passed} for c in checks]})
            if runner.level is SandboxLevel.NONE:
                not_tested.append(NotTested(
                    area="sandbox self-checks",
                    reason="The sandbox is off (backend none). Commands ran on this machine, not isolated.",
                ))
            elif not all(c.passed for c in checks):
                bad = ", ".join(c.name for c in checks if not c.passed)
                return PipelineResult(
                    exit_code=EXIT_PIPELINE_FAILED,
                    message=f"The sandbox self-check failed ({bad}). The run was stopped.",
                )

            run_id = store.start_run(project, sha, runner.level, runner.describe(), trigger, qa.__version__)
            store.audit("qa", "run.start", {"run_id": run_id, "commit": sha, "trigger": trigger})

            scans = run_all(config.scanners, src, runner, out_dir)
            mask = SecretMask(s for scan in scans for s in scan.secret_strings)
            for scan in scans:
                store.audit("qa", "scan", {"run_id": run_id, "scanner": scan.scanner,
                                           "findings": len(scan.findings), **_command_info(scan.command)})
                not_tested.extend(scan.not_tested)

            results, coverage, test_findings, test_gaps, command = _run_tests(adapter, config, src, runner, out_dir)
            not_tested.extend(test_gaps)
            store.audit("qa", "tests", {"run_id": run_id, "results": len(results), **_command_info(command)})
            tests_incomplete = any(n.area == "tests" for n in test_gaps)

            fresh = [f for scan in scans for f in scan.findings] + test_findings
            fresh += _carry_forward(store, project, scans, tests_incomplete, fresh, config)

            # Mask before anything is stored.
            results = [r.model_copy(update={"message": mask.mask_str(r.message)}) for r in results]
            fresh = [
                f.model_copy(update={
                    "message": mask.mask_str(f.message),
                    "snippet": None if f.kind is FindingKind.SECRET else mask.mask(f.snippet),
                })
                for f in fresh
            ]
            not_tested = [n.model_copy(update={"reason": mask.mask_str(n.reason)}) for n in not_tested]

            store.add_test_results(run_id, results)
            store.add_coverage(run_id, coverage)
            store.record_findings(run_id, fresh)
            store.add_not_tested(run_id, not_tested)
            store.finish_run(run_id, RunStatus.FINISHED)
            report = store.build_report(run_id)
            md_path, html_path = write_reports(report, paths.reports)
            store.audit("qa", "run.finish", {"run_id": run_id, "new": report.counts.findings_new})
            code = EXIT_NEW_FINDINGS if report.counts.findings_new else EXIT_CLEAN
            return PipelineResult(exit_code=code, run_id=run_id, report=report, report_md=md_path, report_html=html_path)
    except Exception as exc:  # noqa: BLE001 - the user gets one sentence, not a traceback
        _mark_failed(paths, run_id, exc)
        return PipelineResult(
            exit_code=EXIT_PIPELINE_FAILED, run_id=run_id,
            message=f"The run failed inside the tool ({type(exc).__name__}). See the audit log.",
        )
    finally:
        if src.exists():
            _remove_tree(src)


def _mark_failed(paths: QaPaths, run_id: int | None, exc: Exception) -> None:
    try:
        with Store.open(paths.store) as store:
            if run_id is not None:
                store.finish_run(run_id, RunStatus.FAILED)
            # Only the error class: the message could hold project text.
            store.audit("qa", "run.failed", {"run_id": run_id, "error": type(exc).__name__})
    except Exception:  # noqa: BLE001
        pass
