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

import json
import os
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from qa.models import (
    PROFILE_RANK,
    PROOF_RANK,
    SEVERITY_RANK,
    AuditEntry,
    CoverageFile,
    Finding,
    FindingKind,
    FlakyTest,
    Job,
    JobNeeds,
    JobStatus,
    NotTested,
    Profile,
    ProofLevel,
    ReviewChoice,
    ReviewDecision,
    RunCounts,
    RunInfo,
    RunReport,
    RunStatus,
    SandboxLevel,
    StoredFinding,
    TestOutcome,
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

-- "INSERT OR REPLACE" with an existing id would overwrite a row without
-- firing the two triggers above. Refuse it on every connection.
CREATE TRIGGER IF NOT EXISTS audit_log_no_replace
BEFORE INSERT ON audit_log
WHEN EXISTS (SELECT 1 FROM audit_log WHERE id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'audit log is append-only');
END;
"""

# How long one connection waits for another one that is writing.
_BUSY_TIMEOUT_S = 30.0

# Only the owner may read or write the store file.
_FILE_MODE = 0o600

# SQLite keeps part of the data in these files next to the store file.
_SIDE_FILE_SUFFIXES = ("-wal", "-shm")

_FINDINGS_OF_RUN = """
SELECT f.fingerprint, f.kind, f.tool, f.rule_id, f.severity, f.path, f.line,
       f.message, f.snippet, f.proof_level, f.first_run_id, f.last_run_id,
       rf.is_new
FROM run_findings AS rf
JOIN runs AS r ON r.id = rf.run_id
JOIN findings AS f ON f.project = r.project AND f.fingerprint = rf.fingerprint
WHERE rf.run_id = ?
"""

_ONE_FINDING_OF_RUN = _FINDINGS_OF_RUN + " AND rf.fingerprint = ?"

# "Resolved": seen in the first run (the previous one), not in the second.
_RESOLVED_FINDINGS = (
    _FINDINGS_OF_RUN + " AND rf.fingerprint NOT IN (SELECT fingerprint FROM run_findings WHERE run_id = ?)"
)

_COUNT_RESOLVED = """
SELECT COUNT(*) AS n
FROM run_findings AS rf
WHERE rf.run_id = ?
  AND rf.fingerprint NOT IN (SELECT fingerprint FROM run_findings WHERE run_id = ?)
"""


# A "green" run: tests ran, their results are complete, and no test failed.
# A flaky test does not make a run red: it passed when it was run again.
# Only fixed values from this tool are put into this text.
_GREEN_RUN = (
    f" r.status = '{RunStatus.FINISHED.value}'"
    " AND EXISTS (SELECT 1 FROM test_results AS t WHERE t.run_id = r.id)"
    " AND NOT EXISTS (SELECT 1 FROM test_results AS t WHERE t.run_id = r.id"
    f" AND t.outcome IN ('{TestOutcome.FAILED.value}', '{TestOutcome.ERROR.value}'))"
    " AND NOT EXISTS (SELECT 1 FROM not_tested AS n WHERE n.run_id = r.id AND n.area = 'tests')"
)


class StoreError(RuntimeError):
    """The store file is missing, damaged, or from a newer tool version."""


def _now() -> str:
    """The time now: UTC, ISO 8601, seconds, with a trailing "Z"."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_private(path: Path) -> None:
    """Create the store file if needed. Only the owner may read it.

    This runs BEFORE SQLite opens the file: SQLite gives its side files
    ("-wal", "-shm") the same mode as the store file, and they hold the
    same data.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.close(os.open(path, os.O_RDWR | os.O_CREAT, _FILE_MODE))
    path.chmod(_FILE_MODE)
    for suffix in _SIDE_FILE_SUFFIXES:
        side_file = Path(str(path) + suffix)
        if side_file.exists():
            side_file.chmod(_FILE_MODE)


def _stored_schema_version(conn: sqlite3.Connection) -> int | None:
    """The schema version written in the file, or None for a new file."""
    has_meta = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'").fetchone()
    if has_meta is None:
        return None
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if row is None:
        return None
    try:
        return int(row["value"])
    except ValueError as exc:
        raise StoreError("The store file is damaged: the schema version is not a number.") from exc


def _set_up(conn: sqlite3.Connection) -> None:
    """Check the schema version, then create what is missing.

    The version check comes first: a file from a newer tool is not changed.
    """
    version = _stored_schema_version(conn)
    if version is not None and version > SCHEMA_VERSION:
        raise StoreError(
            f"The store file was made by a newer version of this tool "
            f"(schema {version}, this tool knows schema {SCHEMA_VERSION}). Update the tool."
        )
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # Without this, "INSERT OR REPLACE" deletes a row and the delete trigger
    # of the audit log does not fire. With it, this connection is refused.
    conn.execute("PRAGMA recursive_triggers=ON")
    conn.executescript(SCHEMA)
    if version is None:
        conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )


def _new_id(cursor: sqlite3.Cursor) -> int:
    row_id = cursor.lastrowid
    if row_id is None:
        raise StoreError("The store did not give an ID to a new row.")
    return row_id


def _json_object(value: dict[str, Any] | None) -> str:
    """JSON text of a dict. Other types are refused: a row that is not a
    JSON object could not be read back, and an audit row cannot be fixed."""
    if value is None:
        return "{}"
    if not isinstance(value, dict):
        raise TypeError("Expected a dict.")
    return json.dumps(value)


def _higher_proof(a: ProofLevel, b: ProofLevel) -> ProofLevel:
    return a if PROOF_RANK[a] >= PROOF_RANK[b] else b


def _run_info(row: sqlite3.Row) -> RunInfo:
    return RunInfo(
        id=row["id"],
        project=row["project"],
        commit_sha=row["commit_sha"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        status=row["status"],
        sandbox_level=row["sandbox_level"],
        sandbox_note=row["sandbox_note"],
        trigger=row["trigger"],
        tool_version=row["tool_version"],
    )


def _stored_finding(row: sqlite3.Row, *, is_new: bool) -> StoredFinding:
    return StoredFinding(
        fingerprint=row["fingerprint"],
        kind=row["kind"],
        tool=row["tool"],
        rule_id=row["rule_id"],
        severity=row["severity"],
        path=row["path"],
        line=row["line"],
        message=row["message"],
        snippet=row["snippet"],
        proof_level=row["proof_level"],
        is_new=is_new,
        first_run_id=row["first_run_id"],
        last_run_id=row["last_run_id"],
    )


def _test_result(row: sqlite3.Row) -> TestResult:
    return TestResult(
        test_id=row["test_id"],
        outcome=row["outcome"],
        duration_s=row["duration_s"],
        message=row["message"],
        exception_type=row["exception_type"],
        top_frame=row["top_frame"],
    )


def _job(row: sqlite3.Row) -> Job:
    return Job(
        id=row["id"],
        kind=row["kind"],
        payload=json.loads(row["payload"]),
        needs=JobNeeds(profile=row["needs_profile"], capabilities=json.loads(row["needs_caps"])),
        status=row["status"],
        created_at=row["created_at"],
        claimed_at=row["claimed_at"],
        claimed_by=row["claimed_by"],
        finished_at=row["finished_at"],
        error=row["error"],
    )


def _review_order(finding: StoredFinding) -> tuple[bool, int, int, str, int, str]:
    """Sort key: new first, then proof level and severity (highest first),
    then path, then line. The fingerprint makes the order always the same."""
    return (
        not finding.is_new,
        -PROOF_RANK[finding.proof_level],
        -SEVERITY_RANK[finding.severity],
        finding.path,
        0 if finding.line is None else finding.line,
        finding.fingerprint,
    )


def _why_not(needs: JobNeeds, profile: Profile, capabilities: Sequence[str]) -> str:
    """Why this worker cannot run a job, in simple words. Empty if it can."""
    reasons: list[str] = []
    if PROFILE_RANK[profile] < PROFILE_RANK[needs.profile]:
        reasons.append(f"needs profile {needs.profile.value}, this machine is {profile.value}")
    have = set(capabilities)
    missing = [cap for cap in dict.fromkeys(needs.capabilities) if cap not in have]
    if missing:
        reasons.append("needs " + ", ".join(missing))
    return ", and ".join(reasons)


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
        path = Path(path)
        try:
            _make_private(path)
            # isolation_level=None: this module starts every transaction itself.
            conn = sqlite3.connect(path, timeout=_BUSY_TIMEOUT_S, isolation_level=None)
        except (OSError, sqlite3.Error) as exc:
            raise StoreError(f"Cannot open the store file: {path}") from exc
        conn.row_factory = sqlite3.Row
        try:
            _set_up(conn)
        except sqlite3.Error as exc:
            conn.close()
            raise StoreError(f"Cannot use the store file. It is damaged, locked, or not a store: {path}") from exc
        except BaseException:
            conn.close()
            raise
        return cls(conn, path)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def schema_version(self) -> int:
        version = _stored_schema_version(self._conn)
        if version is None:
            raise StoreError("The store file is damaged: it has no schema version.")
        return version

    # --------------------------------------------------------- transactions

    @contextmanager
    def _transaction(self, begin: str) -> Iterator[None]:
        self._conn.execute(begin)
        try:
            yield
            self._conn.execute("COMMIT")
        except BaseException:
            # Some errors end the transaction by themselves.
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def _write(self) -> AbstractContextManager[None]:
        """One write transaction: all of it is stored, or nothing.

        IMMEDIATE takes the write lock at the start. So two connections
        can never both read the same rows first and then both change them.
        """
        return self._transaction("BEGIN IMMEDIATE")

    def _snapshot(self) -> AbstractContextManager[None]:
        """Several reads that see the same state of the store."""
        return self._transaction("BEGIN DEFERRED")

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
        cursor = self._conn.execute(
            "INSERT INTO runs"
            ' (project, commit_sha, started_at, status, sandbox_level, sandbox_note, "trigger", tool_version)'
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project,
                commit_sha,
                _now(),
                RunStatus.RUNNING.value,
                SandboxLevel(sandbox_level).value,
                sandbox_note,
                trigger,
                tool_version,
            ),
        )
        return _new_id(cursor)

    def finish_run(self, run_id: int, status: RunStatus) -> None:
        """Set ``status`` and ``finished_at``."""
        status = RunStatus(status)
        if status is RunStatus.RUNNING:
            raise ValueError("A finished run cannot have the status 'running'.")
        cursor = self._conn.execute(
            "UPDATE runs SET status = ?, finished_at = ? WHERE id = ?",
            (status.value, _now(), run_id),
        )
        if cursor.rowcount == 0:
            raise KeyError(f"no run with ID {run_id}")

    def get_run(self, run_id: int) -> RunInfo:
        """Raises ``KeyError`` if there is no such run."""
        row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(f"no run with ID {run_id}")
        return _run_info(row)

    def last_run(self, project: str, *, finished_only: bool = True) -> RunInfo | None:
        """The newest run of ``project`` (highest ID), or None."""
        if finished_only:
            row = self._conn.execute(
                "SELECT * FROM runs WHERE project = ? AND status = ? ORDER BY id DESC LIMIT 1",
                (project, RunStatus.FINISHED.value),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT * FROM runs WHERE project = ? ORDER BY id DESC LIMIT 1",
                (project,),
            ).fetchone()
        return None if row is None else _run_info(row)

    def previous_run(self, run_id: int) -> RunInfo | None:
        """The newest FINISHED run of the same project with a lower ID, or None."""
        run = self.get_run(run_id)
        row = self._conn.execute(
            "SELECT * FROM runs WHERE project = ? AND id < ? AND status = ? ORDER BY id DESC LIMIT 1",
            (run.project, run_id, RunStatus.FINISHED.value),
        ).fetchone()
        return None if row is None else _run_info(row)

    # -------------------------------------------------------------- results

    def add_test_results(self, run_id: int, results: Sequence[TestResult]) -> None:
        """Store test results. A second result for the same test_id in the
        same run replaces the first (used after a rerun)."""
        rows = [
            (run_id, r.test_id, r.outcome.value, r.duration_s, r.message, r.exception_type, r.top_frame)
            for r in results
        ]
        with self._write():
            self.get_run(run_id)
            self._conn.executemany(
                "INSERT INTO test_results"
                " (run_id, test_id, outcome, duration_s, message, exception_type, top_frame)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (run_id, test_id) DO UPDATE SET"
                " outcome = excluded.outcome, duration_s = excluded.duration_s, message = excluded.message,"
                " exception_type = excluded.exception_type, top_frame = excluded.top_frame",
                rows,
            )

    def add_coverage(self, run_id: int, files: Sequence[CoverageFile]) -> None:
        # A second entry for the same path in the same run replaces the first.
        rows = [(run_id, f.path, f.lines_valid, f.lines_covered) for f in files]
        with self._write():
            self.get_run(run_id)
            self._conn.executemany(
                "INSERT INTO coverage_files (run_id, path, lines_valid, lines_covered) VALUES (?, ?, ?, ?)"
                " ON CONFLICT (run_id, path) DO UPDATE SET"
                " lines_valid = excluded.lines_valid, lines_covered = excluded.lines_covered",
                rows,
            )

    def add_not_tested(self, run_id: int, items: Sequence[NotTested]) -> None:
        rows = [(run_id, item.area, item.reason) for item in items]
        with self._write():
            self.get_run(run_id)
            self._conn.executemany("INSERT INTO not_tested (run_id, area, reason) VALUES (?, ?, ?)", rows)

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
        findings = list(findings)
        with self._write():
            project = self.get_run(run_id).project
            for finding in findings:
                self._record_one(run_id, project, finding)
            fingerprints = dict.fromkeys(f.fingerprint for f in findings)
            return [self._finding_of_run(run_id, fingerprint) for fingerprint in fingerprints]

    def _record_one(self, run_id: int, project: str, finding: Finding) -> None:
        # All findings with an empty ID would become one finding, and the
        # others would be lost without an error.
        if not finding.fingerprint:
            raise ValueError("A finding has an empty fingerprint.")
        if finding.former and finding.former != finding.fingerprint:
            self._take_over(project, finding)
        known = self._conn.execute(
            "SELECT proof_level FROM findings WHERE project = ? AND fingerprint = ?",
            (project, finding.fingerprint),
        ).fetchone()
        if known is None:
            self._insert_finding(run_id, project, finding)
        else:
            self._update_finding(run_id, project, finding, ProofLevel(known["proof_level"]))

    def _take_over(self, project: str, finding: Finding) -> None:
        """The same finding is stored under the name of an older version: it keeps its history and your decisions."""
        def there(fingerprint: str) -> bool:
            return self._conn.execute("SELECT 1 FROM findings WHERE project = ? AND fingerprint = ?", (project, fingerprint)).fetchone() is not None
        if not there(finding.former):
            return
        if not there(finding.fingerprint):
            self._conn.execute("UPDATE findings SET fingerprint = ?, rule_id = ? WHERE project = ? AND fingerprint = ?",
                               (finding.fingerprint, finding.rule_id, project, finding.former))
            self._conn.execute("UPDATE run_findings SET fingerprint = ? WHERE fingerprint = ? AND run_id IN (SELECT id FROM runs WHERE project = ?)",
                               (finding.fingerprint, finding.former, project))
        # Both are there when a scan ran between the two versions: a decision made since then counts more than the old ones.
        self._conn.execute("UPDATE review_decisions SET fingerprint = ? WHERE project = ? AND fingerprint = ? AND NOT EXISTS"
                           " (SELECT 1 FROM review_decisions WHERE project = ? AND fingerprint = ?)",
                           (finding.fingerprint, project, finding.former, project, finding.fingerprint))

    def _insert_finding(self, run_id: int, project: str, finding: Finding) -> None:
        # Safety rule: a secret is never stored.
        snippet = None if finding.kind is FindingKind.SECRET else finding.snippet
        self._conn.execute(
            "INSERT INTO findings"
            " (project, fingerprint, kind, tool, rule_id, severity, path, line, message, snippet,"
            " proof_level, first_run_id, last_run_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project,
                finding.fingerprint,
                finding.kind.value,
                finding.tool,
                finding.rule_id,
                finding.severity.value,
                finding.path,
                finding.line,
                finding.message,
                snippet,
                finding.proof_level.value,
                run_id,
                run_id,
            ),
        )
        self._conn.execute(
            "INSERT INTO run_findings (run_id, fingerprint, is_new) VALUES (?, ?, 1)",
            (run_id, finding.fingerprint),
        )

    def _update_finding(self, run_id: int, project: str, finding: Finding, stored_level: ProofLevel) -> None:
        level = _higher_proof(stored_level, finding.proof_level)
        self._conn.execute(
            "UPDATE findings SET last_run_id = MAX(last_run_id, ?), path = ?, line = ?, message = ?,"
            " severity = ?, proof_level = ? WHERE project = ? AND fingerprint = ?",
            (
                run_id,
                finding.path,
                finding.line,
                finding.message,
                finding.severity.value,
                level.value,
                project,
                finding.fingerprint,
            ),
        )
        # DO NOTHING: if this run already has the finding, it keeps its
        # "new" mark. That is how a duplicate in one call counts once.
        self._conn.execute(
            "INSERT INTO run_findings (run_id, fingerprint, is_new) VALUES (?, ?, 0)"
            " ON CONFLICT (run_id, fingerprint) DO NOTHING",
            (run_id, finding.fingerprint),
        )

    def _finding_of_run(self, run_id: int, fingerprint: str) -> StoredFinding:
        row = self._conn.execute(_ONE_FINDING_OF_RUN, (run_id, fingerprint)).fetchone()
        if row is None:
            raise KeyError(f"run {run_id} has no finding {fingerprint}")
        return _stored_finding(row, is_new=bool(row["is_new"]))

    def set_proof_level(self, project: str, fingerprint: str, level: ProofLevel) -> bool:
        """Raise the proof level of a finding. Never lowers it.
        Returns True if the level changed. Raises ``KeyError`` if unknown."""
        level = ProofLevel(level)
        with self._write():
            row = self._conn.execute(
                "SELECT proof_level FROM findings WHERE project = ? AND fingerprint = ?",
                (project, fingerprint),
            ).fetchone()
            if row is None:
                raise KeyError(f"project {project} has no finding {fingerprint}")
            if PROOF_RANK[level] <= PROOF_RANK[ProofLevel(row["proof_level"])]:
                return False
            self._conn.execute(
                "UPDATE findings SET proof_level = ? WHERE project = ? AND fingerprint = ?",
                (level.value, project, fingerprint),
            )
            return True

    def findings_for_run(self, run_id: int) -> list[StoredFinding]:
        """All findings seen in the run. Order: new first, then proof level
        (highest first), then severity (highest first), then path, then line."""
        self.get_run(run_id)
        rows = self._conn.execute(_FINDINGS_OF_RUN, (run_id,)).fetchall()
        return sorted((_stored_finding(row, is_new=bool(row["is_new"])) for row in rows), key=_review_order)

    def resolved_findings(self, run_id: int) -> list[StoredFinding]:
        """Findings seen in ``previous_run(run_id)`` but not in this run.
        Empty if there is no previous run."""
        previous = self.previous_run(run_id)
        if previous is None:
            return []
        rows = self._conn.execute(_RESOLVED_FINDINGS, (previous.id, run_id)).fetchall()
        return sorted((_stored_finding(row, is_new=False) for row in rows), key=_review_order)

    def test_results_for_run(self, run_id: int) -> list[TestResult]:
        self.get_run(run_id)
        rows = self._conn.execute(
            "SELECT test_id, outcome, duration_s, message, exception_type, top_frame"
            " FROM test_results WHERE run_id = ? ORDER BY test_id",
            (run_id,),
        ).fetchall()
        return [
            TestResult(
                test_id=row["test_id"],
                outcome=row["outcome"],
                duration_s=row["duration_s"],
                message=row["message"],
                exception_type=row["exception_type"],
                top_frame=row["top_frame"],
            )
            for row in rows
        ]

    def build_report(self, run_id: int) -> RunReport:
        """Everything a report needs, with all counts computed by SQL."""
        with self._snapshot():
            run = self.get_run(run_id)
            seen = self.findings_for_run(run_id)
            return RunReport(
                run=run,
                counts=self._counts(run_id),
                new_findings=[f for f in seen if f.is_new],
                known_findings=[f for f in seen if not f.is_new],
                resolved_findings=self.resolved_findings(run_id),
                not_tested=self._not_tested(run_id),
            )

    def _counts(self, run_id: int) -> RunCounts:
        tests = self._count_groups(
            "SELECT outcome AS name, COUNT(*) AS n FROM test_results WHERE run_id = ? GROUP BY outcome",
            run_id,
        )
        coverage = self._conn.execute(
            "SELECT COALESCE(SUM(lines_valid), 0) AS n_valid, COALESCE(SUM(lines_covered), 0) AS n_covered"
            " FROM coverage_files WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        findings = self._conn.execute(
            "SELECT COUNT(*) AS n_total, COALESCE(SUM(is_new <> 0), 0) AS n_new,"
            " COALESCE(SUM(is_new = 0), 0) AS n_known FROM run_findings WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        return RunCounts(
            tests_total=self._count("SELECT COUNT(*) AS n FROM test_results WHERE run_id = ?", run_id),
            tests_passed=tests.get(TestOutcome.PASSED.value, 0),
            tests_failed=tests.get(TestOutcome.FAILED.value, 0),
            tests_error=tests.get(TestOutcome.ERROR.value, 0),
            tests_skipped=tests.get(TestOutcome.SKIPPED.value, 0),
            tests_flaky=tests.get(TestOutcome.FLAKY.value, 0),
            lines_valid=coverage["n_valid"],
            lines_covered=coverage["n_covered"],
            findings_total=findings["n_total"],
            findings_new=findings["n_new"],
            findings_known=findings["n_known"],
            findings_resolved=self._count_resolved(run_id),
            by_kind=self._count_groups(
                "SELECT f.kind AS name, COUNT(*) AS n FROM run_findings AS rf"
                " JOIN runs AS r ON r.id = rf.run_id"
                " JOIN findings AS f ON f.project = r.project AND f.fingerprint = rf.fingerprint"
                " WHERE rf.run_id = ? GROUP BY f.kind",
                run_id,
            ),
            by_proof_level=self._count_groups(
                "SELECT f.proof_level AS name, COUNT(*) AS n FROM run_findings AS rf"
                " JOIN runs AS r ON r.id = rf.run_id"
                " JOIN findings AS f ON f.project = r.project AND f.fingerprint = rf.fingerprint"
                " WHERE rf.run_id = ? GROUP BY f.proof_level",
                run_id,
            ),
        )

    def _count(self, sql: str, *params: int) -> int:
        return int(self._conn.execute(sql, params).fetchone()["n"])

    def _count_groups(self, sql: str, run_id: int) -> dict[str, int]:
        """Counts per group. A group with no rows is not in the result."""
        return {row["name"]: row["n"] for row in self._conn.execute(sql, (run_id,))}

    def _count_resolved(self, run_id: int) -> int:
        previous = self.previous_run(run_id)
        if previous is None:
            return 0
        return self._count(_COUNT_RESOLVED, previous.id, run_id)

    def _not_tested(self, run_id: int) -> list[NotTested]:
        rows = self._conn.execute(
            "SELECT area, reason FROM not_tested WHERE run_id = ? ORDER BY id",
            (run_id,),
        ).fetchall()
        return [NotTested(area=row["area"], reason=row["reason"]) for row in rows]

    # -------------------------------------------------------------- history

    def runs_of_project(self, project: str, limit: int = 20) -> list[RunInfo]:
        """The newest FINISHED runs of the project, newest first."""
        rows = self._conn.execute(
            "SELECT * FROM runs WHERE project = ? AND status = ? ORDER BY id DESC LIMIT ?",
            (project, RunStatus.FINISHED.value, max(0, limit)),
        ).fetchall()
        return [_run_info(row) for row in rows]

    def not_tested_for_run(self, run_id: int) -> list[NotTested]:
        """The "not tested, and why" entries of the run, in the order they were stored."""
        self.get_run(run_id)
        return self._not_tested(run_id)

    def coverage_for_run(self, run_id: int) -> list[CoverageFile]:
        """Coverage per file of the run, ordered by path."""
        self.get_run(run_id)
        rows = self._conn.execute(
            "SELECT path, lines_valid, lines_covered FROM coverage_files WHERE run_id = ? ORDER BY path",
            (run_id,),
        ).fetchall()
        return [
            CoverageFile(path=row["path"], lines_valid=row["lines_valid"], lines_covered=row["lines_covered"])
            for row in rows
        ]

    def test_history(self, project: str, test_id: str, limit: int = 10) -> list[tuple[RunInfo, TestResult]]:
        """The results of one test in the newest FINISHED runs that have it, newest first."""
        rows = self._conn.execute(
            "SELECT r.*, t.test_id, t.outcome, t.duration_s, t.message, t.exception_type, t.top_frame"
            " FROM test_results AS t JOIN runs AS r ON r.id = t.run_id"
            " WHERE r.project = ? AND r.status = ? AND t.test_id = ?"
            " ORDER BY r.id DESC LIMIT ?",
            (project, RunStatus.FINISHED.value, test_id, max(0, limit)),
        ).fetchall()
        return [(_run_info(row), _test_result(row)) for row in rows]

    def flaky_tests(self, project: str, runs: int = 20) -> list[FlakyTest]:
        """Tests that were flaky in the newest ``runs`` FINISHED runs of the
        project. The test that was flaky most often comes first."""
        rows = self._conn.execute(
            "SELECT t.test_id AS test_id, COUNT(*) AS n, MAX(t.run_id) AS last_run"
            " FROM test_results AS t"
            " WHERE t.outcome = ? AND t.run_id IN ("
            "   SELECT id FROM runs WHERE project = ? AND status = ? ORDER BY id DESC LIMIT ?)"
            " GROUP BY t.test_id ORDER BY n DESC, t.test_id",
            (TestOutcome.FLAKY.value, project, RunStatus.FINISHED.value, max(0, runs)),
        ).fetchall()
        return [FlakyTest(test_id=row["test_id"], times_flaky=row["n"], last_run_id=row["last_run"]) for row in rows]

    def is_green(self, run_id: int) -> bool:
        """True if the run is finished, its tests ran fully, and none failed."""
        self.get_run(run_id)
        row = self._conn.execute("SELECT 1 FROM runs AS r WHERE r.id = ? AND" + _GREEN_RUN, (run_id,)).fetchone()
        return row is not None

    def last_green_run(self, run_id: int) -> RunInfo | None:
        """The newest green run of the same project with a lower ID, or None."""
        run = self.get_run(run_id)
        row = self._conn.execute(
            "SELECT r.* FROM runs AS r WHERE r.project = ? AND r.id < ? AND" + _GREEN_RUN + " ORDER BY r.id DESC LIMIT 1",
            (run.project, run_id),
        ).fetchone()
        return None if row is None else _run_info(row)

    # --------------------------------------------------------------- review

    def add_review_decision(
        self, project: str, fingerprint: str, decision: ReviewChoice, reason: str = ""
    ) -> int:
        """Store one decision about a finding. Returns the ID of the decision.

        Older decisions are kept: the newest one counts. A decision never
        deletes or hides the finding itself. Raises ``KeyError`` if the
        project has no such finding.
        """
        decision = ReviewChoice(decision)
        with self._write():
            known = self._conn.execute(
                "SELECT 1 FROM findings WHERE project = ? AND fingerprint = ?",
                (project, fingerprint),
            ).fetchone()
            if known is None:
                raise KeyError(f"project {project} has no finding {fingerprint}")
            cursor = self._conn.execute(
                "INSERT INTO review_decisions (project, fingerprint, decision, reason, decided_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (project, fingerprint, decision.value, reason, _now()),
            )
            return _new_id(cursor)

    def review_decisions(self, project: str) -> dict[str, ReviewDecision]:
        """The newest decision for each finding of the project. Key: fingerprint."""
        rows = self._conn.execute(
            "SELECT d.fingerprint, d.decision, d.reason, d.decided_at FROM review_decisions AS d"
            " WHERE d.project = ? AND d.id = ("
            "   SELECT MAX(id) FROM review_decisions WHERE project = d.project AND fingerprint = d.fingerprint)",
            (project,),
        ).fetchall()
        return {
            row["fingerprint"]: ReviewDecision(
                fingerprint=row["fingerprint"],
                decision=row["decision"],
                reason=row["reason"],
                decided_at=row["decided_at"],
            )
            for row in rows
        }

    # ----------------------------------------------------------------- jobs

    def enqueue_job(self, kind: str, payload: dict[str, Any] | None = None, needs: JobNeeds | None = None) -> int:
        needs = needs if needs is not None else JobNeeds()
        cursor = self._conn.execute(
            "INSERT INTO jobs (kind, payload, needs_profile, needs_caps, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                kind,
                _json_object(payload),
                needs.profile.value,
                json.dumps(list(needs.capabilities)),
                JobStatus.QUEUED.value,
                _now(),
            ),
        )
        return _new_id(cursor)

    def claim_job(self, worker_id: str, profile: Profile, capabilities: Sequence[str] = ()) -> Job | None:
        """Give the oldest QUEUED job that this worker can run, or None.

        A worker can run a job when ``PROFILE_RANK[profile] >=
        PROFILE_RANK[job.needs.profile]`` and every capability the job needs
        is in ``capabilities``. The claim is atomic: two workers never get
        the same job. A job the worker cannot run stays QUEUED.
        """
        profile = Profile(profile)
        with self._write():
            for job in self._queued_jobs():
                if _why_not(job.needs, profile, capabilities):
                    continue
                self._conn.execute(
                    "UPDATE jobs SET status = ?, claimed_at = ?, claimed_by = ? WHERE id = ?",
                    (JobStatus.CLAIMED.value, _now(), worker_id, job.id),
                )
                return self.get_job(job.id)
            return None

    def _queued_jobs(self) -> list[Job]:
        """All QUEUED jobs, oldest first."""
        return self.jobs_with_status(JobStatus.QUEUED)

    def jobs_with_status(self, status: JobStatus) -> list[Job]:
        """All jobs with this status, oldest first."""
        rows = self._conn.execute(
            "SELECT * FROM jobs WHERE status = ? ORDER BY id",
            (JobStatus(status).value,),
        ).fetchall()
        return [_job(row) for row in rows]

    def _require_claimed(self, job_id: int) -> None:
        job = self.get_job(job_id)
        if job.status is not JobStatus.CLAIMED:
            raise ValueError(f"Job {job_id} is not claimed. Its status is '{job.status.value}'.")

    def complete_job(self, job_id: int, error: str | None = None) -> None:
        """Mark a CLAIMED job DONE, or FAILED when ``error`` is given."""
        status = JobStatus.DONE if error is None else JobStatus.FAILED
        with self._write():
            self._require_claimed(job_id)
            self._conn.execute(
                "UPDATE jobs SET status = ?, finished_at = ?, error = ? WHERE id = ?",
                (status.value, _now(), error, job_id),
            )

    def release_job(self, job_id: int) -> None:
        """Put a CLAIMED job back to QUEUED (the worker died or gave up)."""
        with self._write():
            self._require_claimed(job_id)
            self._conn.execute(
                "UPDATE jobs SET status = ?, claimed_at = NULL, claimed_by = NULL WHERE id = ?",
                (JobStatus.QUEUED.value, job_id),
            )

    def get_job(self, job_id: int) -> Job:
        row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(f"no job with ID {job_id}")
        return _job(row)

    def waiting_jobs(self, profile: Profile, capabilities: Sequence[str] = ()) -> list[WaitingJob]:
        """QUEUED jobs this worker can NOT run, each with a simple reason,
        for example ``"needs profile gpu-24, this machine is none"`` or
        ``"needs kvm"``."""
        profile = Profile(profile)
        waiting: list[WaitingJob] = []
        for job in self._queued_jobs():
            reason = _why_not(job.needs, profile, capabilities)
            if reason:
                waiting.append(WaitingJob(job=job, reason=reason))
        return waiting

    # ---------------------------------------------------------------- audit

    def audit(self, actor: str, action: str, detail: dict[str, Any] | None = None) -> int:
        """Append one line to the audit log. Returns its ID."""
        cursor = self._conn.execute(
            "INSERT INTO audit_log (at, actor, action, detail) VALUES (?, ?, ?, ?)",
            (_now(), actor, action, _json_object(detail)),
        )
        return _new_id(cursor)

    def audit_entries(self, limit: int = 200) -> list[AuditEntry]:
        """The newest ``limit`` entries, oldest first."""
        # In SQLite a negative LIMIT means "no limit". Do not pass one on.
        if limit <= 0:
            return []
        rows = self._conn.execute(
            "SELECT id, at, actor, action, detail FROM"
            " (SELECT id, at, actor, action, detail FROM audit_log ORDER BY id DESC LIMIT ?)"
            " ORDER BY id",
            (limit,),
        ).fetchall()
        return [
            AuditEntry(
                id=row["id"],
                at=row["at"],
                actor=row["actor"],
                action=row["action"],
                detail=json.loads(row["detail"]),
            )
            for row in rows
        ]
