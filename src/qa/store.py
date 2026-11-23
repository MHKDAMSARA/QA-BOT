"""The store: one SQLite file for runs, results, findings, jobs and the audit log.

CONTRACT FILE. The schema and the method signatures below are fixed. Other
modules are written against them. Fill in the method bodies; do not change
names, parameters or return types.

Rules:

* Every number in a report comes from here (``build_report``), never from a
  model.
* The audit log is append-only. The database itself refuses UPDATE and
  DELETE on it (see the triggers in ``SCHEMA``).
* A finding is never deleted. A finding that is not seen any more is simply
  not linked to the new run.
* ``proof_level`` only goes up, never down.
* All timestamps are UTC, ISO 8601, for example ``2026-11-23T10:15:00Z``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from qa.models import (
    AuditEntry,
    CoverageFile,
    Finding,
    Job,
    JobNeeds,
    NotTested,
    Profile,
    ProofLevel,
    RunInfo,
    RunReport,
    RunStatus,
    SandboxLevel,
    StoredFinding,
    TestResult,
    WaitingJob,
)

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    project       TEXT NOT NULL,
    commit_sha    TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT NOT NULL,
    sandbox_level TEXT NOT NULL,
    sandbox_note  TEXT NOT NULL DEFAULT '',
    trigger       TEXT NOT NULL DEFAULT 'manual',
    tool_version  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS runs_project ON runs(project, id);

CREATE TABLE IF NOT EXISTS test_results (
    run_id         INTEGER NOT NULL REFERENCES runs(id),
    test_id        TEXT NOT NULL,
    outcome        TEXT NOT NULL,
    duration_s     REAL NOT NULL DEFAULT 0,
    message        TEXT NOT NULL DEFAULT '',
    exception_type TEXT NOT NULL DEFAULT '',
    top_frame      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, test_id)
);

CREATE TABLE IF NOT EXISTS coverage_files (
    run_id        INTEGER NOT NULL REFERENCES runs(id),
    path          TEXT NOT NULL,
    lines_valid   INTEGER NOT NULL,
    lines_covered INTEGER NOT NULL,
    PRIMARY KEY (run_id, path)
);

-- One row per finding per project. Never deleted.
CREATE TABLE IF NOT EXISTS findings (
    project      TEXT NOT NULL,
    fingerprint  TEXT NOT NULL,
    kind         TEXT NOT NULL,
    tool         TEXT NOT NULL,
    rule_id      TEXT NOT NULL,
    severity     TEXT NOT NULL,
    path         TEXT NOT NULL DEFAULT '',
    line         INTEGER,
    message      TEXT NOT NULL DEFAULT '',
    snippet      TEXT,
    proof_level  TEXT NOT NULL,
    first_run_id INTEGER NOT NULL REFERENCES runs(id),
    last_run_id  INTEGER NOT NULL REFERENCES runs(id),
    PRIMARY KEY (project, fingerprint)
);

-- Which findings were seen in which run, and if the run saw them first.
CREATE TABLE IF NOT EXISTS run_findings (
    run_id      INTEGER NOT NULL REFERENCES runs(id),
    fingerprint TEXT NOT NULL,
    is_new      INTEGER NOT NULL,
    PRIMARY KEY (run_id, fingerprint)
);

CREATE TABLE IF NOT EXISTS not_tested (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    area   TEXT NOT NULL,
    reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    kind          TEXT NOT NULL,
    payload       TEXT NOT NULL DEFAULT '{}',   -- JSON object
    needs_profile TEXT NOT NULL DEFAULT 'none',
    needs_caps    TEXT NOT NULL DEFAULT '[]',   -- JSON list of strings
    status        TEXT NOT NULL DEFAULT 'queued',
    created_at    TEXT NOT NULL,
    claimed_at    TEXT,
    claimed_by    TEXT,
    finished_at   TEXT,
    error         TEXT
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, id);

CREATE TABLE IF NOT EXISTS review_decisions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project     TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    decision    TEXT NOT NULL,   -- 'accept', 'reject', 'later'
    reason      TEXT NOT NULL DEFAULT '',
    decided_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    at     TEXT NOT NULL,
    actor  TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}'   -- JSON object
);

CREATE TRIGGER IF NOT EXISTS audit_log_no_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit log is append-only');
END;

CREATE TRIGGER IF NOT EXISTS audit_log_no_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit log is append-only');
END;
"""


class StoreError(RuntimeError):
    """The store file is missing, damaged, or from a newer tool version."""


class Store:
    """One open store file. Use as a context manager::

        with Store.open(path) as store:
            run_id = store.start_run(...)
    """

    def __init__(self, conn: sqlite3.Connection, path: Path) -> None:
        self._conn = conn
        self.path = path

    # ----------------------------------------------------------------- open

    @classmethod
    def open(cls, path: Path) -> "Store":
        """Open (and create if needed) the store at ``path``.

        Creates the parent directory. Sets WAL mode and foreign keys ON.
        Creates the schema and writes ``schema_version`` into ``meta``.
        The store file is readable by its owner only (mode 600).
        Raises ``StoreError`` if the file was made by a NEWER schema version.
        """
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def schema_version(self) -> int:
        raise NotImplementedError

    # ----------------------------------------------------------------- runs

    def start_run(
        self,
        project: str,
        commit_sha: str,
        sandbox_level: SandboxLevel,
        sandbox_note: str = "",
        trigger: str = "manual",
        tool_version: str = "",
    ) -> int:
        """Insert a run with status RUNNING. Returns the run ID."""
        raise NotImplementedError

    def finish_run(self, run_id: int, status: RunStatus) -> None:
        """Set ``status`` and ``finished_at``."""
        raise NotImplementedError

    def get_run(self, run_id: int) -> RunInfo:
        """Raises ``KeyError`` if there is no such run."""
        raise NotImplementedError

    def last_run(self, project: str, *, finished_only: bool = True) -> RunInfo | None:
        """The newest run of ``project`` (highest ID), or None."""
        raise NotImplementedError

    def previous_run(self, run_id: int) -> RunInfo | None:
        """The newest FINISHED run of the same project with a lower ID, or None."""
        raise NotImplementedError

    # -------------------------------------------------------------- results

    def add_test_results(self, run_id: int, results: Sequence[TestResult]) -> None:
        """Store test results. A second result for the same test_id in the
        same run replaces the first (used after a rerun)."""
        raise NotImplementedError

    def add_coverage(self, run_id: int, files: Sequence[CoverageFile]) -> None:
        raise NotImplementedError

    def add_not_tested(self, run_id: int, items: Sequence[NotTested]) -> None:
        raise NotImplementedError

    def record_findings(self, run_id: int, findings: Sequence[Finding]) -> list[StoredFinding]:
        """Link ``findings`` to the run and say which are new.

        For each finding (the project is the run's project):

        * fingerprint not yet in ``findings`` for this project -> insert it,
          ``first_run_id = last_run_id = run_id``, ``is_new = True``.
        * fingerprint already there -> ``is_new = False``; update
          ``last_run_id``, ``path``, ``line``, ``message``, ``severity``;
          raise ``proof_level`` if the new one is higher, never lower it.
        * A finding of kind SECRET is always stored with ``snippet = NULL``,
          whatever the caller passed.
        * The same fingerprint twice in one call counts once.

        Returns the stored findings of this call, in input order.
        Runs in one transaction.
        """
        raise NotImplementedError

    def set_proof_level(self, project: str, fingerprint: str, level: ProofLevel) -> bool:
        """Raise the proof level of a finding. Never lowers it.
        Returns True if the level changed. Raises ``KeyError`` if unknown."""
        raise NotImplementedError

    def findings_for_run(self, run_id: int) -> list[StoredFinding]:
        """All findings seen in the run. Order: new first, then proof level
        (highest first), then severity (highest first), then path, then line."""
        raise NotImplementedError

    def resolved_findings(self, run_id: int) -> list[StoredFinding]:
        """Findings seen in ``previous_run(run_id)`` but not in this run.
        Empty if there is no previous run."""
        raise NotImplementedError

    def test_results_for_run(self, run_id: int) -> list[TestResult]:
        raise NotImplementedError

    def build_report(self, run_id: int) -> RunReport:
        """Everything a report needs, with all counts computed by SQL."""
        raise NotImplementedError

    # ----------------------------------------------------------------- jobs

    def enqueue_job(self, kind: str, payload: dict[str, Any] | None = None, needs: JobNeeds | None = None) -> int:
        raise NotImplementedError

    def claim_job(self, worker_id: str, profile: Profile, capabilities: Sequence[str] = ()) -> Job | None:
        """Give the oldest QUEUED job that this worker can run, or None.

        A worker can run a job when ``PROFILE_RANK[profile] >=
        PROFILE_RANK[job.needs.profile]`` and every capability the job needs
        is in ``capabilities``. The claim is atomic: two workers never get
        the same job. A job the worker cannot run stays QUEUED.
        """
        raise NotImplementedError

    def complete_job(self, job_id: int, error: str | None = None) -> None:
        """Mark a CLAIMED job DONE, or FAILED when ``error`` is given."""
        raise NotImplementedError

    def release_job(self, job_id: int) -> None:
        """Put a CLAIMED job back to QUEUED (the worker died or gave up)."""
        raise NotImplementedError

    def get_job(self, job_id: int) -> Job:
        raise NotImplementedError

    def waiting_jobs(self, profile: Profile, capabilities: Sequence[str] = ()) -> list[WaitingJob]:
        """QUEUED jobs this worker can NOT run, each with a simple reason,
        for example ``"needs profile gpu-24, this machine is none"`` or
        ``"needs kvm"``."""
        raise NotImplementedError

    # ---------------------------------------------------------------- audit

    def audit(self, actor: str, action: str, detail: dict[str, Any] | None = None) -> int:
        """Append one line to the audit log. Returns its ID."""
        raise NotImplementedError

    def audit_entries(self, limit: int = 200) -> list[AuditEntry]:
        """The newest ``limit`` entries, oldest first."""
        raise NotImplementedError
