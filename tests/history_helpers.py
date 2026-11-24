"""Test helpers that put runs into a store without running a pipeline."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence

from qa.models import (
    CoverageFile,
    Finding,
    FindingKind,
    NotTested,
    ProofLevel,
    RunStatus,
    SandboxLevel,
    Severity,
    TestOutcome,
    TestResult,
)
from qa.store import Store

COMMIT_A = "a" * 40
COMMIT_B = "b" * 40


def test_id(name: str) -> str:
    return f"tests/test_a.py::{name}"


test_id.__test__ = False  # type: ignore[attr-defined]  # a helper, not a test


def result(
    name: str,
    outcome: TestOutcome = TestOutcome.PASSED,
    duration: float = 0.0,
    exception_type: str = "",
    message: str = "",
    top_frame: str = "",
) -> TestResult:
    return TestResult(
        test_id=test_id(name),
        outcome=outcome,
        duration_s=duration,
        exception_type=exception_type,
        message=message,
        top_frame=top_frame,
    )


def fingerprint(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8")).hexdigest()[:32]


def finding(
    name: str,
    kind: FindingKind = FindingKind.SAST,
    severity: Severity = Severity.UNKNOWN,
    proof: ProofLevel = ProofLevel.TOOL_REPORTED,
    **other: object,
) -> Finding:
    values: dict[str, object] = {
        "fingerprint": fingerprint(name),
        "kind": kind,
        "tool": "tool",
        "rule_id": name,
        "severity": severity,
        "path": "app/x.py",
        "line": 3,
        "message": f"message of {name}",
        "proof_level": proof,
    }
    values.update(other)
    return Finding.model_validate(values)


def add_run(
    store: Store,
    project: str = "demo",
    commit: str = COMMIT_A,
    results: Sequence[TestResult] = (),
    findings: Sequence[Finding] = (),
    coverage: Sequence[CoverageFile] = (),
    not_tested: Sequence[NotTested] = (),
    status: RunStatus = RunStatus.FINISHED,
) -> int:
    """Store one run. ``status`` RUNNING leaves the run not finished."""
    run_id = store.start_run(project, commit, SandboxLevel.NONE, "sandbox: none (test)")
    store.add_test_results(run_id, list(results))
    store.add_coverage(run_id, list(coverage))
    store.record_findings(run_id, list(findings))
    store.add_not_tested(run_id, list(not_tested))
    if status is not RunStatus.RUNNING:
        store.finish_run(run_id, status)
    return run_id
