"""Tests for qa.store. They use real SQLite files in a temp folder. No mocks."""

from __future__ import annotations

import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from qa.models import (
    CoverageFile,
    Finding,
    FindingKind,
    JobNeeds,
    JobStatus,
    NotTested,
    Profile,
    ProofLevel,
    RunCounts,
    RunStatus,
    SandboxLevel,
    Severity,
    TestOutcome,
    TestResult,
)
from qa.store import SCHEMA_VERSION, Store, StoreError

TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "qa.sqlite"


@pytest.fixture
def store(db_path: Path) -> Iterator[Store]:
    with Store.open(db_path) as opened:
        yield opened


@pytest.fixture
def open_umask() -> Iterator[None]:
    """A wide umask, so a new file is NOT private unless the store makes it so."""
    old = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(old)


def make_finding(fingerprint: str, **changes: Any) -> Finding:
    fields: dict[str, Any] = {
        "fingerprint": fingerprint,
        "kind": FindingKind.SAST,
        "tool": "opengrep",
        "rule_id": "rule-1",
        "severity": Severity.MEDIUM,
        "path": "app/a.py",
        "line": 10,
        "message": "a problem",
    }
    fields.update(changes)
    return Finding(**fields)


def finished_run(store: Store, findings: Sequence[Finding] = (), project: str = "demo") -> int:
    run_id = store.start_run(project, "abc123", SandboxLevel.BASIC)
    store.record_findings(run_id, findings)
    store.finish_run(run_id, RunStatus.FINISHED)
    return run_id


def raw_query(path: Path, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
    """Read the file with plain sqlite3, not through the Store."""
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def raw_execute(path: Path, sql: str, params: Sequence[Any] = ()) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def file_mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def fingerprints(findings: Sequence[Finding]) -> list[str]:
    return [f.fingerprint for f in findings]


# --------------------------------------------------------------------------
# Open
# --------------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="POSIX only: file modes, time zones and pipes work differently on Windows")
def test_open_creates_parent_dirs_and_a_file_with_mode_600(tmp_path: Path, open_umask: None) -> None:
    path = tmp_path / "new" / "deeper" / "qa.sqlite"
    with Store.open(path):
        assert path.is_file()
        assert file_mode(path) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX only: file modes, time zones and pipes work differently on Windows")
def test_open_makes_an_existing_file_private(db_path: Path) -> None:
    Store.open(db_path).close()
    db_path.chmod(0o644)
    with Store.open(db_path):
        assert file_mode(db_path) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX only: file modes, time zones and pipes work differently on Windows")
def test_wal_side_file_is_private_too(db_path: Path, open_umask: None) -> None:
    with Store.open(db_path) as store:
        store.audit("qa", "something.written")
        wal = Path(str(db_path) + "-wal")
        assert wal.is_file()
        assert file_mode(wal) == 0o600


def test_open_sets_wal_mode_and_foreign_keys(store: Store, db_path: Path) -> None:
    assert raw_query(db_path, "PRAGMA journal_mode") == [("wal",)]
    # Foreign keys are a setting of the connection, so ask the store's own one.
    with pytest.raises(sqlite3.IntegrityError):
        store._conn.execute("INSERT INTO not_tested (run_id, area, reason) VALUES (999, 'a', 'b')")


def test_schema_version_is_written(store: Store, db_path: Path) -> None:
    assert store.schema_version() == SCHEMA_VERSION
    assert raw_query(db_path, "SELECT value FROM meta WHERE key = 'schema_version'") == [(str(SCHEMA_VERSION),)]


def test_reopen_keeps_data(db_path: Path) -> None:
    with Store.open(db_path) as store:
        run_id = store.start_run("demo", "abc123", SandboxLevel.GVISOR, sandbox_note="note", trigger="nightly")
        store.add_test_results(run_id, [TestResult(test_id="t::one", outcome=TestOutcome.FAILED, message="boom")])
        store.record_findings(run_id, [make_finding("fp-1", message="kept")])
        store.finish_run(run_id, RunStatus.FINISHED)
        job_id = store.enqueue_job("run", {"commit": "abc123"}, JobNeeds(profile=Profile.GPU_16, capabilities=["kvm"]))
        store.audit("qa", "run.start", {"run_id": run_id})

    with Store.open(db_path) as store:
        run = store.get_run(run_id)
        assert (run.project, run.commit_sha, run.status) == ("demo", "abc123", RunStatus.FINISHED)
        assert (run.sandbox_level, run.sandbox_note, run.trigger) == (SandboxLevel.GVISOR, "note", "nightly")
        assert [(r.test_id, r.outcome, r.message) for r in store.test_results_for_run(run_id)] == [
            ("t::one", TestOutcome.FAILED, "boom")
        ]
        assert [(f.fingerprint, f.message) for f in store.findings_for_run(run_id)] == [("fp-1", "kept")]
        job = store.get_job(job_id)
        assert job.payload == {"commit": "abc123"}
        assert job.needs == JobNeeds(profile=Profile.GPU_16, capabilities=["kvm"])
        assert [(e.action, e.detail) for e in store.audit_entries()] == [("run.start", {"run_id": run_id})]
        assert store.schema_version() == SCHEMA_VERSION


def test_open_refuses_a_newer_schema_version_and_does_not_change_the_file(db_path: Path) -> None:
    Store.open(db_path).close()
    newer = str(SCHEMA_VERSION + 1)
    raw_execute(db_path, "UPDATE meta SET value = ? WHERE key = 'schema_version'", (newer,))
    raw_execute(db_path, "DROP TABLE not_tested")  # pretend the newer tool has no such table

    with pytest.raises(StoreError, match="newer"):
        Store.open(db_path)

    assert raw_query(db_path, "SELECT value FROM meta WHERE key = 'schema_version'") == [(newer,)]
    assert raw_query(db_path, "SELECT name FROM sqlite_master WHERE name = 'not_tested'") == []


def test_open_accepts_the_same_schema_version(db_path: Path) -> None:
    Store.open(db_path).close()
    with Store.open(db_path) as store:
        assert store.schema_version() == SCHEMA_VERSION


def test_close_closes_the_connection(db_path: Path) -> None:
    store = Store.open(db_path)
    store.audit("qa", "before.close")
    store.close()
    with pytest.raises(sqlite3.ProgrammingError):
        store.audit("qa", "after.close")
    with Store.open(db_path) as reopened:
        assert [e.action for e in reopened.audit_entries()] == ["before.close"]


def test_open_writes_a_missing_schema_version(db_path: Path) -> None:
    Store.open(db_path).close()
    raw_execute(db_path, "DELETE FROM meta")
    with Store.open(db_path) as store:
        assert store.schema_version() == SCHEMA_VERSION


def test_schema_version_raises_when_the_file_has_none(store: Store, db_path: Path) -> None:
    raw_execute(db_path, "DELETE FROM meta")
    with pytest.raises(StoreError):
        store.schema_version()


def test_open_refuses_a_file_that_is_not_a_database(db_path: Path) -> None:
    db_path.write_bytes(b"this is not a database\n" * 500)
    with pytest.raises(StoreError):
        Store.open(db_path)


def test_open_refuses_a_damaged_schema_version(db_path: Path) -> None:
    Store.open(db_path).close()
    raw_execute(db_path, "UPDATE meta SET value = 'many' WHERE key = 'schema_version'")
    with pytest.raises(StoreError):
        Store.open(db_path)


def test_open_refuses_a_directory(tmp_path: Path) -> None:
    with pytest.raises(StoreError):
        Store.open(tmp_path)


# --------------------------------------------------------------------------
# Runs
# --------------------------------------------------------------------------


def test_start_and_finish_run(store: Store) -> None:
    run_id = store.start_run("demo", "abc123", SandboxLevel.BASIC, tool_version="0.1.0")
    run = store.get_run(run_id)
    assert run.status is RunStatus.RUNNING
    assert run.finished_at is None
    assert run.tool_version == "0.1.0"
    assert run.trigger == "manual"

    store.finish_run(run_id, RunStatus.FAILED)
    run = store.get_run(run_id)
    assert run.status is RunStatus.FAILED
    assert run.finished_at is not None


def test_run_ids_go_up(store: Store) -> None:
    first = store.start_run("demo", "a", SandboxLevel.NONE)
    second = store.start_run("demo", "b", SandboxLevel.NONE)
    assert second > first


def test_unknown_run_raises_key_error(store: Store) -> None:
    with pytest.raises(KeyError):
        store.get_run(999)
    with pytest.raises(KeyError):
        store.finish_run(999, RunStatus.FINISHED)
    with pytest.raises(KeyError):
        store.previous_run(999)
    with pytest.raises(KeyError):
        store.findings_for_run(999)
    with pytest.raises(KeyError):
        store.build_report(999)


def test_finish_run_refuses_the_status_running(store: Store) -> None:
    run_id = store.start_run("demo", "abc123", SandboxLevel.BASIC)
    with pytest.raises(ValueError):
        store.finish_run(run_id, RunStatus.RUNNING)
    assert store.get_run(run_id).finished_at is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX only: file modes, time zones and pipes work differently on Windows")
def test_timestamps_are_utc_iso_with_z(store: Store) -> None:
    # A local time zone far from UTC: a store that used local time would be 9 hours off.
    old_tz = os.environ.get("TZ")
    os.environ["TZ"] = "JST-9"
    time.tzset()
    try:
        run_id = store.start_run("demo", "abc123", SandboxLevel.BASIC)
        store.finish_run(run_id, RunStatus.FINISHED)
        job_id = store.enqueue_job("run")
        store.claim_job("w1", Profile.NONE)
        store.complete_job(job_id)
        store.audit("qa", "x")
    finally:
        if old_tz is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = old_tz
        time.tzset()

    run = store.get_run(run_id)
    job = store.get_job(job_id)
    stamps = [run.started_at, run.finished_at, job.created_at, job.claimed_at, job.finished_at]
    stamps.append(store.audit_entries()[0].at)
    now = datetime.now(UTC)
    for stamp in stamps:
        assert stamp is not None and TIMESTAMP.fullmatch(stamp), stamp
        written = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        assert abs((now - written).total_seconds()) < 120


def test_last_run_only_counts_finished_runs_by_default(store: Store) -> None:
    assert store.last_run("demo") is None
    finished = finished_run(store)
    failed = store.start_run("demo", "b", SandboxLevel.BASIC)
    store.finish_run(failed, RunStatus.FAILED)
    running = store.start_run("demo", "c", SandboxLevel.BASIC)
    finished_run(store, project="other")

    last = store.last_run("demo")
    assert last is not None and last.id == finished
    newest = store.last_run("demo", finished_only=False)
    assert newest is not None and newest.id == running


def test_previous_run_skips_failed_runs_and_other_projects(store: Store) -> None:
    first = finished_run(store)
    assert store.previous_run(first) is None

    failed = store.start_run("demo", "b", SandboxLevel.BASIC)
    store.finish_run(failed, RunStatus.FAILED)
    store.start_run("demo", "c", SandboxLevel.BASIC)  # still running
    finished_run(store, project="other")
    current = store.start_run("demo", "d", SandboxLevel.BASIC)

    previous = store.previous_run(current)
    assert previous is not None and previous.id == first


# --------------------------------------------------------------------------
# Test results, coverage, not tested
# --------------------------------------------------------------------------


def test_a_second_result_for_the_same_test_replaces_the_first(store: Store) -> None:
    run_id = store.start_run("demo", "abc123", SandboxLevel.BASIC)
    store.add_test_results(
        run_id,
        [
            TestResult(test_id="t::a", outcome=TestOutcome.FAILED, message="first try", duration_s=1.5),
            TestResult(test_id="t::b", outcome=TestOutcome.PASSED),
        ],
    )
    store.add_test_results(run_id, [TestResult(test_id="t::a", outcome=TestOutcome.FLAKY, message="passed alone")])

    results = store.test_results_for_run(run_id)
    assert [(r.test_id, r.outcome, r.message, r.duration_s) for r in results] == [
        ("t::a", TestOutcome.FLAKY, "passed alone", 0.0),
        ("t::b", TestOutcome.PASSED, "", 0.0),
    ]


def test_a_second_coverage_entry_for_the_same_file_replaces_the_first(store: Store) -> None:
    run_id = store.start_run("demo", "abc123", SandboxLevel.BASIC)
    store.add_coverage(run_id, [CoverageFile(path="app/a.py", lines_valid=10, lines_covered=2)])
    store.add_coverage(run_id, [CoverageFile(path="app/a.py", lines_valid=12, lines_covered=9)])

    counts = store.build_report(run_id).counts
    assert (counts.lines_valid, counts.lines_covered) == (12, 9)


def test_results_of_an_unknown_run_are_refused_and_nothing_is_stored(store: Store, db_path: Path) -> None:
    with pytest.raises(KeyError):
        store.add_test_results(999, [TestResult(test_id="t::a", outcome=TestOutcome.PASSED)])
    with pytest.raises(KeyError):
        store.add_coverage(999, [CoverageFile(path="a.py", lines_valid=1, lines_covered=1)])
    with pytest.raises(KeyError):
        store.add_not_tested(999, [NotTested(area="x", reason="y")])
    with pytest.raises(KeyError):
        store.record_findings(999, [make_finding("fp-1")])
    with pytest.raises(KeyError):
        store.test_results_for_run(999)

    for count_rows in (
        "SELECT COUNT(*) FROM test_results",
        "SELECT COUNT(*) FROM coverage_files",
        "SELECT COUNT(*) FROM not_tested",
        "SELECT COUNT(*) FROM findings",
        "SELECT COUNT(*) FROM run_findings",
    ):
        assert raw_query(db_path, count_rows) == [(0,)], count_rows
    # The store is still usable: no transaction was left open.
    assert store.start_run("demo", "abc123", SandboxLevel.BASIC) > 0


# --------------------------------------------------------------------------
# Findings
# --------------------------------------------------------------------------


def test_first_run_is_all_new_and_second_run_has_zero_new(store: Store) -> None:
    findings = [make_finding("fp-1"), make_finding("fp-2"), make_finding("fp-3")]

    run_1 = store.start_run("demo", "abc123", SandboxLevel.BASIC)
    stored_1 = store.record_findings(run_1, findings)
    store.finish_run(run_1, RunStatus.FINISHED)
    assert fingerprints(stored_1) == ["fp-1", "fp-2", "fp-3"]
    assert [f.is_new for f in stored_1] == [True, True, True]
    assert all(f.first_run_id == run_1 and f.last_run_id == run_1 for f in stored_1)

    run_2 = store.start_run("demo", "abc123", SandboxLevel.BASIC)
    stored_2 = store.record_findings(run_2, findings)
    store.finish_run(run_2, RunStatus.FINISHED)
    assert fingerprints(stored_2) == ["fp-1", "fp-2", "fp-3"]
    assert [f.is_new for f in stored_2] == [False, False, False]
    assert all(f.first_run_id == run_1 and f.last_run_id == run_2 for f in stored_2)

    report_1 = store.build_report(run_1)
    report_2 = store.build_report(run_2)
    assert (report_1.counts.findings_new, report_1.counts.findings_known) == (3, 0)
    assert (report_2.counts.findings_new, report_2.counts.findings_known) == (0, 3)
    assert report_2.new_findings == []
    assert sorted(fingerprints(report_2.known_findings)) == ["fp-1", "fp-2", "fp-3"]
    # The first run still shows its findings as new.
    assert [f.is_new for f in store.findings_for_run(run_1)] == [True, True, True]


def test_findings_are_kept_per_project(store: Store) -> None:
    finished_run(store, [make_finding("fp-1")], project="one")
    run_other = store.start_run("two", "abc123", SandboxLevel.BASIC)
    stored = store.record_findings(run_other, [make_finding("fp-1")])
    assert [f.is_new for f in stored] == [True]
    assert stored[0].first_run_id == run_other


def test_a_known_finding_gets_the_new_place_text_and_severity(store: Store, db_path: Path) -> None:
    run_1 = finished_run(store, [make_finding("fp-1", snippet="old code")])
    run_2 = store.start_run("demo", "def456", SandboxLevel.BASIC)
    moved = make_finding("fp-1", path="app/moved.py", line=None, message="new text", severity=Severity.CRITICAL)

    stored = store.record_findings(run_2, [moved])[0]

    assert (stored.path, stored.line, stored.message, stored.severity) == (
        "app/moved.py",
        None,
        "new text",
        Severity.CRITICAL,
    )
    assert (stored.first_run_id, stored.last_run_id, stored.is_new) == (run_1, run_2, False)
    assert raw_query(db_path, "SELECT COUNT(*) FROM findings") == [(1,)]


def test_proof_level_goes_up_with_a_later_run_and_never_down(store: Store) -> None:
    finished_run(store, [make_finding("fp-1", proof_level=ProofLevel.TOOL_REPORTED)])

    run_2 = store.start_run("demo", "abc123", SandboxLevel.BASIC)
    raised = store.record_findings(run_2, [make_finding("fp-1", proof_level=ProofLevel.REPRODUCED)])
    assert raised[0].proof_level is ProofLevel.REPRODUCED

    run_3 = store.start_run("demo", "abc123", SandboxLevel.BASIC)
    lower = store.record_findings(run_3, [make_finding("fp-1", proof_level=ProofLevel.IDEA)])
    assert lower[0].proof_level is ProofLevel.REPRODUCED
    assert store.findings_for_run(run_3)[0].proof_level is ProofLevel.REPRODUCED


def test_set_proof_level_raises_the_level_and_never_lowers_it(store: Store) -> None:
    run_id = finished_run(store, [make_finding("fp-1", proof_level=ProofLevel.TOOL_REPORTED)])

    assert store.set_proof_level("demo", "fp-1", ProofLevel.CONFIRMED) is True
    assert store.findings_for_run(run_id)[0].proof_level is ProofLevel.CONFIRMED

    assert store.set_proof_level("demo", "fp-1", ProofLevel.REPRODUCED) is False
    assert store.set_proof_level("demo", "fp-1", ProofLevel.CONFIRMED) is False
    assert store.findings_for_run(run_id)[0].proof_level is ProofLevel.CONFIRMED


def test_set_proof_level_of_an_unknown_finding_raises_key_error(store: Store) -> None:
    finished_run(store, [make_finding("fp-1")])
    with pytest.raises(KeyError):
        store.set_proof_level("demo", "no-such-fingerprint", ProofLevel.CONFIRMED)
    with pytest.raises(KeyError):
        store.set_proof_level("other-project", "fp-1", ProofLevel.CONFIRMED)


def test_secret_snippet_is_never_stored(db_path: Path) -> None:
    leaked_text = "FAKE-KEY-VALUE-for-the-store-test"
    code_text = "cursor.execute(query_for_snippet_check)"
    with Store.open(db_path) as store:
        run_1 = store.start_run("demo", "abc123", SandboxLevel.BASIC)
        stored = store.record_findings(
            run_1,
            [
                make_finding("fp-secret", kind=FindingKind.SECRET, tool="betterleaks", snippet=leaked_text),
                make_finding("fp-code", kind=FindingKind.SAST, snippet=code_text),
            ],
        )
        assert stored[0].snippet is None
        assert stored[1].snippet == code_text

        # The same secret reported again in a later run is not stored either.
        run_2 = store.start_run("demo", "abc123", SandboxLevel.BASIC)
        again = store.record_findings(
            run_2, [make_finding("fp-secret", kind=FindingKind.SECRET, tool="betterleaks", snippet=leaked_text)]
        )
        assert again[0].snippet is None
        assert [f.snippet for f in store.findings_for_run(run_2)] == [None]

    assert raw_query(db_path, "SELECT snippet FROM findings WHERE fingerprint = 'fp-secret'") == [(None,)]
    # Look at the raw bytes too. The code snippet proves that this check can see text.
    file_bytes = db_path.read_bytes()
    assert code_text.encode() in file_bytes
    assert leaked_text.encode() not in file_bytes


def test_the_same_fingerprint_twice_in_one_call_counts_once(store: Store, db_path: Path) -> None:
    run_id = store.start_run("demo", "abc123", SandboxLevel.BASIC)
    stored = store.record_findings(
        run_id,
        [
            make_finding("fp-b"),
            make_finding("fp-a", proof_level=ProofLevel.TOOL_REPORTED),
            make_finding("fp-b"),
            make_finding("fp-a", proof_level=ProofLevel.REPRODUCED),
        ],
    )

    assert fingerprints(stored) == ["fp-b", "fp-a"]  # input order, each once
    assert [f.is_new for f in stored] == [True, True]
    assert stored[1].proof_level is ProofLevel.REPRODUCED  # the higher level is not lost
    assert raw_query(db_path, "SELECT COUNT(*) FROM findings") == [(2,)]
    assert raw_query(db_path, "SELECT COUNT(*) FROM run_findings") == [(2,)]
    counts = store.build_report(run_id).counts
    assert (counts.findings_total, counts.findings_new, counts.findings_known) == (2, 2, 0)


def test_recording_a_finding_again_in_the_same_run_keeps_it_new(store: Store) -> None:
    run_id = store.start_run("demo", "abc123", SandboxLevel.BASIC)
    store.record_findings(run_id, [make_finding("fp-1")])
    again = store.record_findings(run_id, [make_finding("fp-1"), make_finding("fp-2")])

    assert [(f.fingerprint, f.is_new) for f in again] == [("fp-1", True), ("fp-2", True)]
    counts = store.build_report(run_id).counts
    assert (counts.findings_total, counts.findings_new, counts.findings_known) == (2, 2, 0)


def test_record_findings_stores_all_or_nothing(store: Store, db_path: Path) -> None:
    run_id = store.start_run("demo", "abc123", SandboxLevel.BASIC)
    with pytest.raises(ValueError):
        store.record_findings(run_id, [make_finding("fp-good"), make_finding("")])

    assert raw_query(db_path, "SELECT COUNT(*) FROM findings") == [(0,)]
    assert raw_query(db_path, "SELECT COUNT(*) FROM run_findings") == [(0,)]
    assert store.findings_for_run(run_id) == []
    # The good finding was rolled back, so it is new when it comes again.
    assert [f.is_new for f in store.record_findings(run_id, [make_finding("fp-good")])] == [True]


def test_record_findings_with_no_findings(store: Store) -> None:
    run_id = store.start_run("demo", "abc123", SandboxLevel.BASIC)
    assert store.record_findings(run_id, []) == []
    assert store.findings_for_run(run_id) == []


def test_a_finding_missing_in_the_second_run_is_resolved(store: Store) -> None:
    run_1 = finished_run(store, [make_finding("fp-stays"), make_finding("fp-gone", message="was here")])
    run_2 = finished_run(store, [make_finding("fp-stays")])

    resolved = store.resolved_findings(run_2)
    assert [(f.fingerprint, f.message, f.is_new) for f in resolved] == [("fp-gone", "was here", False)]
    assert (resolved[0].first_run_id, resolved[0].last_run_id) == (run_1, run_1)
    assert store.resolved_findings(run_1) == []  # no previous run
    assert store.build_report(run_2).counts.findings_resolved == 1

    # A finding is never deleted. When it comes back it is known, not new.
    run_3 = store.start_run("demo", "abc123", SandboxLevel.BASIC)
    back = store.record_findings(run_3, [make_finding("fp-gone")])
    assert [(f.is_new, f.first_run_id, f.last_run_id) for f in back] == [(False, run_1, run_3)]
    assert fingerprints(store.resolved_findings(run_3)) == ["fp-stays"]


def test_resolved_findings_compare_with_the_last_finished_run_only(store: Store) -> None:
    finished_run(store, [make_finding("fp-1"), make_finding("fp-2")])
    broken = store.start_run("demo", "abc123", SandboxLevel.BASIC)
    store.record_findings(broken, [make_finding("fp-1")])
    store.finish_run(broken, RunStatus.FAILED)  # the pipeline broke: its list is not complete
    finished_run(store, [make_finding("fp-other-project")], project="other")

    current = store.start_run("demo", "abc123", SandboxLevel.BASIC)
    store.record_findings(current, [make_finding("fp-1")])

    assert fingerprints(store.resolved_findings(current)) == ["fp-2"]


def test_findings_for_run_order(store: Store) -> None:
    finished_run(store, [make_finding("known-critical", severity=Severity.CRITICAL)])
    run_id = store.start_run("demo", "abc123", SandboxLevel.BASIC)
    store.record_findings(
        run_id,
        [
            make_finding("new-b-line-7", severity=Severity.HIGH, path="b.py", line=7),
            make_finding("known-critical", severity=Severity.CRITICAL),
            make_finding("new-low", severity=Severity.LOW),
            make_finding("new-a-line-9", severity=Severity.HIGH, path="a.py", line=9),
            make_finding("new-reproduced", severity=Severity.INFO, proof_level=ProofLevel.REPRODUCED),
            make_finding("new-a-no-line", severity=Severity.HIGH, path="a.py", line=None),
            make_finding("new-a-line-2", severity=Severity.HIGH, path="a.py", line=2),
        ],
    )

    assert fingerprints(store.findings_for_run(run_id)) == [
        "new-reproduced",  # new, highest proof level
        "new-a-no-line",  # then severity high: a.py before b.py, no line first
        "new-a-line-2",
        "new-a-line-9",
        "new-b-line-7",
        "new-low",
        "known-critical",  # known findings come last, even a critical one
    ]


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------


def test_build_report_counts_match_a_hand_counted_run(store: Store) -> None:
    # Run 1: three findings.
    run_1 = finished_run(
        store,
        [
            make_finding("fp-a", kind=FindingKind.SAST, severity=Severity.HIGH),
            make_finding("fp-b", kind=FindingKind.DEPENDENCY, tool="osv-scanner"),
            make_finding("fp-c", kind=FindingKind.SECRET, tool="betterleaks"),
        ],
    )
    # Noise that must not be counted: another project, and a failed run of this project.
    noise = store.start_run("other", "zzz", SandboxLevel.NONE)
    store.add_test_results(noise, [TestResult(test_id="t::noise", outcome=TestOutcome.FAILED)])
    store.add_coverage(noise, [CoverageFile(path="noise.py", lines_valid=1000, lines_covered=1000)])
    store.add_not_tested(noise, [NotTested(area="noise", reason="noise")])
    store.record_findings(noise, [make_finding("fp-a"), make_finding("fp-noise")])
    store.finish_run(noise, RunStatus.FINISHED)

    # Run 2: 8 tests = 3 passed, 2 failed, 1 error, 1 skipped, 1 flaky.
    run_2 = store.start_run("demo", "def456", SandboxLevel.GVISOR, sandbox_note="sandbox: gvisor")
    outcomes = {
        "t::p1": TestOutcome.PASSED,
        "t::p2": TestOutcome.PASSED,
        "t::p3": TestOutcome.PASSED,
        "t::f1": TestOutcome.FAILED,
        "t::f2": TestOutcome.FAILED,
        "t::e1": TestOutcome.ERROR,
        "t::s1": TestOutcome.SKIPPED,
        "t::k1": TestOutcome.FAILED,  # replaced below: it passed when run again alone
    }
    store.add_test_results(run_2, [TestResult(test_id=t, outcome=o) for t, o in outcomes.items()])
    store.add_test_results(run_2, [TestResult(test_id="t::k1", outcome=TestOutcome.FLAKY)])
    # Coverage: 10 + 20 = 30 lines, 7 + 5 = 12 covered.
    store.add_coverage(
        run_2,
        [
            CoverageFile(path="app/a.py", lines_valid=10, lines_covered=7),
            CoverageFile(path="app/b.py", lines_valid=20, lines_covered=5),
        ],
    )
    # Findings: fp-a and fp-c are known, fp-d and fp-e are new, fp-b is gone.
    store.record_findings(
        run_2,
        [
            make_finding("fp-a", kind=FindingKind.SAST, severity=Severity.HIGH),
            make_finding("fp-c", kind=FindingKind.SECRET, tool="betterleaks"),
            make_finding("fp-d", kind=FindingKind.TEST_FAILURE, tool="pytest", proof_level=ProofLevel.REPRODUCED),
            make_finding("fp-e", kind=FindingKind.SAST),
        ],
    )
    store.add_not_tested(
        run_2,
        [
            NotTested(area="dependency scan", reason="osv-scanner is not installed."),
            NotTested(area="coverage of c.py", reason="The file was not imported."),
        ],
    )
    store.finish_run(run_2, RunStatus.FINISHED)

    report = store.build_report(run_2)

    assert report.run == store.get_run(run_2)
    assert report.run.sandbox_note == "sandbox: gvisor"
    assert report.counts == RunCounts(
        tests_total=8,
        tests_passed=3,
        tests_failed=2,
        tests_error=1,
        tests_skipped=1,
        tests_flaky=1,
        lines_valid=30,
        lines_covered=12,
        findings_total=4,
        findings_new=2,
        findings_known=2,
        findings_resolved=1,
        by_kind={"sast": 2, "secret": 1, "test_failure": 1},
        by_proof_level={"tool_reported": 3, "reproduced": 1},
    )
    assert fingerprints(report.new_findings) == ["fp-d", "fp-e"]
    assert fingerprints(report.known_findings) == ["fp-a", "fp-c"]
    assert fingerprints(report.resolved_findings) == ["fp-b"]
    assert all(f.is_new for f in report.new_findings)
    assert not any(f.is_new for f in report.known_findings)
    assert report.not_tested == [
        NotTested(area="dependency scan", reason="osv-scanner is not installed."),
        NotTested(area="coverage of c.py", reason="The file was not imported."),
    ]

    # The first run is not changed by the second one.
    first = store.build_report(run_1).counts
    assert (first.findings_total, first.findings_new, first.findings_known, first.findings_resolved) == (3, 3, 0, 0)
    assert first.by_kind == {"sast": 1, "dependency": 1, "secret": 1}
    assert first.by_proof_level == {"tool_reported": 3}
    assert (first.tests_total, first.lines_valid, first.lines_covered) == (0, 0, 0)


def test_build_report_of_an_empty_run_is_all_zero(store: Store) -> None:
    run_id = store.start_run("demo", "abc123", SandboxLevel.BASIC)
    report = store.build_report(run_id)
    assert report.counts == RunCounts()
    assert report.new_findings == []
    assert report.known_findings == []
    assert report.resolved_findings == []
    assert report.not_tested == []
    assert report.run.status is RunStatus.RUNNING


def test_proof_level_counts_use_the_stored_level(store: Store) -> None:
    run_id = finished_run(store, [make_finding("fp-1"), make_finding("fp-2")])
    store.set_proof_level("demo", "fp-2", ProofLevel.CONFIRMED)
    assert store.build_report(run_id).counts.by_proof_level == {"tool_reported": 1, "confirmed": 1}


# --------------------------------------------------------------------------
# Jobs
# --------------------------------------------------------------------------


def test_enqueue_and_get_job(store: Store) -> None:
    plain = store.enqueue_job("run")
    full = store.enqueue_job("run", {"commit": "abc", "n": 2}, JobNeeds(profile=Profile.GPU_24, capabilities=["kvm"]))

    job = store.get_job(plain)
    assert (job.kind, job.payload, job.needs, job.status) == ("run", {}, JobNeeds(), JobStatus.QUEUED)
    assert (job.claimed_at, job.claimed_by, job.finished_at, job.error) == (None, None, None, None)
    job = store.get_job(full)
    assert job.payload == {"commit": "abc", "n": 2}
    assert job.needs == JobNeeds(profile=Profile.GPU_24, capabilities=["kvm"])

    with pytest.raises(KeyError):
        store.get_job(999)


def test_enqueue_job_refuses_a_payload_that_is_not_a_dict(store: Store, db_path: Path) -> None:
    not_a_dict: Any = ["not", "a", "dict"]
    with pytest.raises(TypeError):
        store.enqueue_job("run", not_a_dict)
    assert raw_query(db_path, "SELECT COUNT(*) FROM jobs") == [(0,)]


def test_claim_gives_the_oldest_job_first_then_none(store: Store) -> None:
    first = store.enqueue_job("run", {"n": 1})
    second = store.enqueue_job("run", {"n": 2})

    job = store.claim_job("worker-1", Profile.NONE)
    assert job is not None
    assert (job.id, job.status, job.claimed_by, job.payload) == (first, JobStatus.CLAIMED, "worker-1", {"n": 1})
    assert job.claimed_at is not None
    assert store.get_job(first) == job

    job = store.claim_job("worker-1", Profile.NONE)
    assert job is not None and job.id == second
    assert store.claim_job("worker-1", Profile.NONE) is None


def test_claim_respects_the_profile_rank(store: Store) -> None:
    job_id = store.enqueue_job("label", needs=JobNeeds(profile=Profile.GPU_16))

    for too_weak in (Profile.NONE, Profile.CPU_SMALL, Profile.GPU_8_12):
        assert store.claim_job("weak", too_weak) is None
    assert store.get_job(job_id).status is JobStatus.QUEUED

    job = store.claim_job("same", Profile.GPU_16)
    assert job is not None and job.id == job_id

    stronger_id = store.enqueue_job("label", needs=JobNeeds(profile=Profile.GPU_16))
    job = store.claim_job("strong", Profile.GPU_48_PLUS)
    assert job is not None and job.id == stronger_id


def test_claim_respects_capabilities(store: Store) -> None:
    job_id = store.enqueue_job("emulator", needs=JobNeeds(capabilities=["kvm", "adb"]))

    assert store.claim_job("w", Profile.GPU_48_PLUS) is None
    assert store.claim_job("w", Profile.GPU_48_PLUS, ["kvm"]) is None
    assert store.claim_job("w", Profile.GPU_48_PLUS, ["adb", "gpu"]) is None
    assert store.get_job(job_id).status is JobStatus.QUEUED

    job = store.claim_job("w", Profile.NONE, ["gpu", "adb", "kvm"])
    assert job is not None and job.id == job_id


def test_claim_skips_a_job_it_cannot_run_and_leaves_it_queued(store: Store) -> None:
    needs_gpu = store.enqueue_job("label", needs=JobNeeds(profile=Profile.GPU_24))
    needs_kvm = store.enqueue_job("scan", needs=JobNeeds(capabilities=["kvm"]))
    plain = store.enqueue_job("run")

    job = store.claim_job("small", Profile.CPU_SMALL)
    assert job is not None and job.id == plain
    assert store.get_job(needs_gpu).status is JobStatus.QUEUED
    assert store.get_job(needs_kvm).status is JobStatus.QUEUED
    assert store.get_job(needs_gpu).claimed_by is None
    assert store.claim_job("small", Profile.CPU_SMALL) is None


def test_two_stores_on_the_same_file_get_different_jobs(db_path: Path) -> None:
    with Store.open(db_path) as store_a, Store.open(db_path) as store_b:
        first = store_a.enqueue_job("run")
        second = store_a.enqueue_job("run")

        job_a = store_a.claim_job("a", Profile.NONE)
        job_b = store_b.claim_job("b", Profile.NONE)

        assert job_a is not None and job_b is not None
        assert (job_a.id, job_b.id) == (first, second)
        assert store_a.claim_job("a", Profile.NONE) is None
        assert store_b.claim_job("b", Profile.NONE) is None
        assert store_b.get_job(first).claimed_by == "a"
        assert store_a.get_job(second).claimed_by == "b"


def test_claim_waits_for_another_writer_and_then_sees_its_change(store: Store, db_path: Path) -> None:
    first = store.enqueue_job("run")
    second = store.enqueue_job("run")

    # Another connection is in the middle of taking the first job.
    other = sqlite3.connect(db_path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    other.execute("UPDATE jobs SET status = 'claimed', claimed_by = 'other' WHERE id = ?", (first,))

    results: list[Any] = []

    def claim() -> None:
        try:
            with Store.open(db_path) as own_store:
                results.append(own_store.claim_job("thread", Profile.NONE))
        except Exception as exc:  # shown by the assert below
            results.append(exc)

    thread = threading.Thread(target=claim, daemon=True)
    thread.start()
    thread.join(timeout=0.5)
    assert thread.is_alive(), "claim_job did not wait for the other writer"

    other.execute("COMMIT")
    other.close()
    thread.join(timeout=60)
    assert not thread.is_alive()

    assert len(results) == 1
    assert not isinstance(results[0], Exception), results[0]
    assert results[0] is not None and results[0].id == second
    assert store.get_job(first).claimed_by == "other"


def test_many_workers_never_claim_the_same_job(store: Store, db_path: Path) -> None:
    job_ids = [store.enqueue_job("run", {"n": n}) for n in range(60)]
    worker_names = [f"worker-{n}" for n in range(6)]
    claimed: dict[str, list[int]] = {name: [] for name in worker_names}
    errors: list[Exception] = []
    start = threading.Barrier(len(worker_names))

    def work(name: str) -> None:
        try:
            with Store.open(db_path) as own_store:
                start.wait(timeout=30)
                # One worker can never get more jobs than there are. The
                # limit stops a broken store from making this loop endless.
                for _ in range(len(job_ids) + 1):
                    job = own_store.claim_job(name, Profile.NONE)
                    if job is None:
                        return
                    claimed[name].append(job.id)
        except Exception as exc:  # shown by the assert below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(name,), daemon=True) for name in worker_names]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    assert errors == []
    assert not any(thread.is_alive() for thread in threads)
    all_claimed = [job_id for ids in claimed.values() for job_id in ids]
    assert sorted(all_claimed) == job_ids  # every job exactly once
    for name, ids in claimed.items():
        for job_id in ids:
            assert store.get_job(job_id).claimed_by == name


def test_release_job_puts_it_back_in_the_queue(store: Store) -> None:
    job_id = store.enqueue_job("run")
    store.claim_job("worker-1", Profile.NONE)

    store.release_job(job_id)

    job = store.get_job(job_id)
    assert (job.status, job.claimed_at, job.claimed_by) == (JobStatus.QUEUED, None, None)
    again = store.claim_job("worker-2", Profile.NONE)
    assert again is not None
    assert (again.id, again.claimed_by) == (job_id, "worker-2")


def test_release_job_needs_a_claimed_job(store: Store) -> None:
    job_id = store.enqueue_job("run")
    with pytest.raises(ValueError):
        store.release_job(job_id)  # queued, not claimed
    with pytest.raises(KeyError):
        store.release_job(999)

    store.claim_job("worker-1", Profile.NONE)
    store.complete_job(job_id)
    with pytest.raises(ValueError):
        store.release_job(job_id)  # done
    assert store.get_job(job_id).status is JobStatus.DONE


def test_complete_job_without_error_is_done(store: Store) -> None:
    job_id = store.enqueue_job("run")
    store.claim_job("worker-1", Profile.NONE)

    store.complete_job(job_id)

    job = store.get_job(job_id)
    assert (job.status, job.error, job.claimed_by) == (JobStatus.DONE, None, "worker-1")
    assert job.finished_at is not None
    assert store.claim_job("worker-2", Profile.NONE) is None  # a done job is not given out again


def test_complete_job_with_error_is_failed(store: Store) -> None:
    job_id = store.enqueue_job("run")
    store.claim_job("worker-1", Profile.NONE)

    store.complete_job(job_id, error="The test command timed out.")

    job = store.get_job(job_id)
    assert (job.status, job.error) == (JobStatus.FAILED, "The test command timed out.")
    assert job.finished_at is not None
    assert store.claim_job("worker-2", Profile.NONE) is None


def test_complete_job_needs_a_claimed_job(store: Store) -> None:
    job_id = store.enqueue_job("run")
    with pytest.raises(ValueError):
        store.complete_job(job_id)  # queued, not claimed
    assert store.get_job(job_id).status is JobStatus.QUEUED
    with pytest.raises(KeyError):
        store.complete_job(999)

    store.claim_job("worker-1", Profile.NONE)
    store.complete_job(job_id, error="first")
    with pytest.raises(ValueError):
        store.complete_job(job_id)  # already failed: the result is not changed
    job = store.get_job(job_id)
    assert (job.status, job.error) == (JobStatus.FAILED, "first")


def test_waiting_jobs_give_a_simple_reason(store: Store) -> None:
    store.enqueue_job("run")  # can run anywhere
    needs_profile = store.enqueue_job("label", needs=JobNeeds(profile=Profile.GPU_24))
    needs_cap = store.enqueue_job("scan", needs=JobNeeds(capabilities=["kvm"]))
    needs_both = store.enqueue_job("emu", needs=JobNeeds(profile=Profile.GPU_24, capabilities=["kvm", "adb"]))
    needs_two_caps = store.enqueue_job("emu", needs=JobNeeds(capabilities=["adb", "kvm"]))

    waiting = store.waiting_jobs(Profile.NONE)
    assert [(w.job.id, w.reason) for w in waiting] == [
        (needs_profile, "needs profile gpu-24, this machine is none"),
        (needs_cap, "needs kvm"),
        (needs_both, "needs profile gpu-24, this machine is none, and needs kvm, adb"),
        (needs_two_caps, "needs adb, kvm"),
    ]
    assert all(w.job.status is JobStatus.QUEUED for w in waiting)

    # Only what is really missing is named.
    waiting = store.waiting_jobs(Profile.CPU_SMALL, ["adb"])
    assert [(w.job.id, w.reason) for w in waiting] == [
        (needs_profile, "needs profile gpu-24, this machine is cpu-small"),
        (needs_cap, "needs kvm"),
        (needs_both, "needs profile gpu-24, this machine is cpu-small, and needs kvm"),
        (needs_two_caps, "needs kvm"),
    ]

    assert store.waiting_jobs(Profile.GPU_24, ["kvm", "adb"]) == []


def test_waiting_jobs_lists_only_queued_jobs(store: Store) -> None:
    claimed = store.enqueue_job("scan", needs=JobNeeds(capabilities=["kvm"]))
    store.claim_job("has-kvm", Profile.NONE, ["kvm"])
    queued = store.enqueue_job("scan", needs=JobNeeds(capabilities=["kvm"]))

    assert [w.job.id for w in store.waiting_jobs(Profile.NONE)] == [queued]
    assert store.get_job(claimed).status is JobStatus.CLAIMED


# --------------------------------------------------------------------------
# Audit log
# --------------------------------------------------------------------------


def test_audit_entries_are_kept_in_order_with_their_detail(store: Store) -> None:
    first = store.audit("qa", "run.start", {"run_id": 1, "tools": ["pytest", "opengrep"]})
    second = store.audit("user", "review.accept")

    assert second > first
    entries = store.audit_entries()
    assert [(e.id, e.actor, e.action, e.detail) for e in entries] == [
        (first, "qa", "run.start", {"run_id": 1, "tools": ["pytest", "opengrep"]}),
        (second, "user", "review.accept", {}),
    ]
    assert all(TIMESTAMP.fullmatch(e.at) for e in entries)


def test_audit_entries_limit_gives_the_newest_oldest_first(store: Store) -> None:
    for n in range(5):
        store.audit("qa", f"step.{n}")

    assert [e.action for e in store.audit_entries(limit=2)] == ["step.3", "step.4"]
    assert [e.action for e in store.audit_entries(limit=50)] == [f"step.{n}" for n in range(5)]
    assert store.audit_entries(limit=0) == []
    assert store.audit_entries(limit=-1) == []


def test_audit_refuses_a_detail_that_is_not_a_dict(store: Store) -> None:
    not_a_dict: Any = ["a", "list"]
    with pytest.raises(TypeError):
        store.audit("qa", "bad", not_a_dict)
    with pytest.raises(TypeError):
        store.audit("qa", "bad", {"path": Path("/not/json")})
    assert store.audit_entries() == []


CHANGE_AUDIT_SQL = [
    "UPDATE audit_log SET action = 'changed'",
    "UPDATE audit_log SET detail = '{}' WHERE id = 1",
    "DELETE FROM audit_log",
    "DELETE FROM audit_log WHERE id = 1",
]

# REPLACE deletes the old row without firing the delete trigger. The
# audit_log_no_replace trigger refuses it on every connection.
REPLACE_AUDIT_SQL = [
    "INSERT OR REPLACE INTO audit_log (id, at, actor, action) VALUES (1, 'x', 'x', 'replaced')",
    "REPLACE INTO audit_log (id, at, actor, action) VALUES (2, 'x', 'x', 'replaced')",
]


@pytest.mark.parametrize("sql", CHANGE_AUDIT_SQL + REPLACE_AUDIT_SQL)
def test_the_database_refuses_update_and_delete_on_the_audit_log(db_path: Path, sql: str) -> None:
    with Store.open(db_path) as store:
        store.audit("qa", "run.start", {"run_id": 1})
        store.audit("qa", "run.finish", {"run_id": 1})
        before = store.audit_entries()

        # Plain sqlite3, not the Store: the file itself must refuse.
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            raw_execute(db_path, sql)

        assert store.audit_entries() == before
        assert [e.action for e in before] == ["run.start", "run.finish"]


@pytest.mark.parametrize("sql", CHANGE_AUDIT_SQL + REPLACE_AUDIT_SQL)
def test_the_store_connection_cannot_change_the_audit_log(store: Store, sql: str) -> None:
    store.audit("qa", "run.start", {"run_id": 1})
    store.audit("qa", "run.finish", {"run_id": 1})
    before = store.audit_entries()

    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store._conn.execute(sql)

    assert store.audit_entries() == before
    assert store.audit("qa", "still.works") > before[-1].id
