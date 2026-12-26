"""The data of the AI QA engineer, in one SQLite file (studio.sqlite).

Tables: projects, pages (what exploring found), cases (the test cases), runs,
results (one case on one device in one run), steps (with a picture), bugs, and
events (the live feed of a project and of its runs).

The worker thread writes and the hub reads, so the file uses WAL: a read never
waits for a write. Every function opens its own short connection.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
KINDS = ("web", "linux", "windows", "android")  # linux and windows: desktop apps in the test machines of qa.lab
DEVICES = ("desktop", "tablet", "phone")
CASE_KINDS = ("positive", "negative", "boundary", "layout", "access", "speed", "permission")
PRIORITIES = ("high", "medium", "low")
RESULT_STATES = ("waiting", "running", "passed", "failed", "blocked", "skipped")
PAGE_LIMITS = (0, 25, 50, 100)  # how many pages of a web app are read; 0: the usual few
BUG_STATES = ("new", "confirmed", "fixed", "retest", "closed")
SEVERITY_OF = {"high": "high", "medium": "medium", "low": "low"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS projects (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  kind TEXT NOT NULL,
  url TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  login_user TEXT NOT NULL DEFAULT '',
  login_secret TEXT NOT NULL DEFAULT '',
  may_change INTEGER NOT NULL DEFAULT 0,
  devices TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'new',
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  max_pages INTEGER NOT NULL DEFAULT 0,
  other_user TEXT NOT NULL DEFAULT '',
  other_secret TEXT NOT NULL DEFAULT '',
  run_days TEXT NOT NULL DEFAULT '',
  run_at TEXT NOT NULL DEFAULT '',
  last_auto TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS access (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  url TEXT NOT NULL,
  name TEXT NOT NULL,
  state TEXT NOT NULL,
  reason TEXT NOT NULL,
  marks TEXT NOT NULL,
  data TEXT NOT NULL,
  decision TEXT NOT NULL DEFAULT '',
  who TEXT NOT NULL DEFAULT '',
  UNIQUE (project_id, who, url)
);
CREATE TABLE IF NOT EXISTS accounts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  who TEXT NOT NULL,
  secret TEXT NOT NULL,
  UNIQUE (project_id, who)
);
CREATE TABLE IF NOT EXISTS pages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  url TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  snapshot TEXT NOT NULL,
  seen_at TEXT NOT NULL,
  UNIQUE (project_id, url)
);
CREATE TABLE IF NOT EXISTS cases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  number INTEGER NOT NULL,
  feature TEXT NOT NULL,
  title TEXT NOT NULL,
  kind TEXT NOT NULL,
  priority TEXT NOT NULL,
  page_url TEXT NOT NULL,
  steps TEXT NOT NULL,
  checks TEXT NOT NULL,
  expected TEXT NOT NULL,
  test_data TEXT NOT NULL DEFAULT '',
  changes_data INTEGER NOT NULL DEFAULT 0,
  source TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  retired INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  UNIQUE (project_id, number)
);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  number INTEGER NOT NULL,
  state TEXT NOT NULL,
  devices TEXT NOT NULL,
  created_at TEXT NOT NULL,
  started_at TEXT NOT NULL DEFAULT '',
  ended_at TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  picks TEXT NOT NULL DEFAULT '',
  auto INTEGER NOT NULL DEFAULT 0,
  UNIQUE (project_id, number)
);
CREATE TABLE IF NOT EXISTS results (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
  device TEXT NOT NULL,
  state TEXT NOT NULL,
  actual TEXT NOT NULL DEFAULT '',
  ms INTEGER NOT NULL DEFAULT 0,
  tries INTEGER NOT NULL DEFAULT 0,
  bug_id INTEGER,
  evidence TEXT NOT NULL DEFAULT '{}',
  UNIQUE (run_id, case_id, device)
);
CREATE TABLE IF NOT EXISTS steps (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  result_id INTEGER NOT NULL REFERENCES results(id) ON DELETE CASCADE,
  n INTEGER NOT NULL,
  text TEXT NOT NULL,
  state TEXT NOT NULL,
  picture TEXT NOT NULL DEFAULT '',
  at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bugs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  number INTEGER NOT NULL,
  title TEXT NOT NULL,
  severity TEXT NOT NULL,
  state TEXT NOT NULL,
  case_id INTEGER,
  first_run_id INTEGER,
  last_run_id INTEGER,
  device TEXT NOT NULL,
  expected TEXT NOT NULL,
  actual TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE (project_id, number)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id INTEGER NOT NULL,
  run_id INTEGER,
  at TEXT NOT NULL,
  kind TEXT NOT NULL,
  text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audits (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id INTEGER NOT NULL,
  report_id TEXT NOT NULL,
  url TEXT NOT NULL,
  made_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_by_run ON events (run_id, id);
CREATE INDEX IF NOT EXISTS events_by_project ON events (project_id, id);
CREATE INDEX IF NOT EXISTS results_by_run ON results (run_id);
CREATE INDEX IF NOT EXISTS bugs_by_project ON bugs (project_id, state);
"""


class StudioError(Exception):
    """A wrong request to the data, said in one sentence."""


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Project:
    id: int
    name: str
    kind: str
    url: str
    description: str
    login_user: str
    login_secret: str
    may_change: bool
    devices: list[str]
    state: str
    note: str
    created_at: str
    max_pages: int = 0
    other_user: str = ""  # the second test account (see qa.studio.access)
    other_secret: str = ""
    run_days: str = ""  # the runs that start by themselves (see qa.studio.schedule)
    run_at: str = ""  # local time, HH:MM
    last_auto: str = ""  # the day of the newest one


@dataclass
class Case:
    id: int
    project_id: int
    number: int
    feature: str
    title: str
    kind: str
    priority: str
    page_url: str
    steps: list[dict[str, Any]]
    checks: list[dict[str, Any]]
    expected: str
    test_data: str
    changes_data: bool
    source: str
    enabled: bool

    @property
    def code(self) -> str:
        return f"TC-{self.number:02d}"


@dataclass
class Run:
    id: int
    project_id: int
    number: int
    state: str
    devices: list[str]
    created_at: str
    started_at: str
    ended_at: str
    note: str
    picks: list[tuple[int, str]] = field(default_factory=list)  # (case id, screen): only these; empty: all tests
    auto: bool = False  # it started by itself


@dataclass
class Result:
    id: int
    run_id: int
    case_id: int
    device: str
    state: str
    actual: str
    ms: int
    tries: int
    bug_id: int | None
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class Step:
    id: int
    result_id: int
    n: int
    text: str
    state: str
    picture: str
    at: str


@dataclass
class Bug:
    id: int
    project_id: int
    number: int
    title: str
    severity: str
    state: str
    case_id: int | None
    first_run_id: int | None
    last_run_id: int | None
    device: str
    expected: str
    actual: str
    fingerprint: str
    created_at: str
    updated_at: str

    @property
    def code(self) -> str:
        return f"BUG-{self.number}"


@dataclass
class Event:
    id: int
    project_id: int
    run_id: int | None
    at: str
    kind: str
    text: str


@dataclass
class Seen:
    """One page of the main user, and what the second user gets there."""

    url: str
    name: str
    state: str  # shown, refused, leak (the page is refused, its data is not), own (other content), unknown
    reason: str
    marks: list[str] = field(default_factory=list)
    data: list[dict[str, Any]] = field(default_factory=list)  # {"url", "marks", "got"}
    decision: str = ""  # "", "private" or "shared"
    id: int = 0
    who: str = ""  # see Account


VISITOR = "(visitor)"
MAX_ACCOUNTS = 6


@dataclass
class Account:
    """Another user of the app, next to the main test account."""

    who: str  # "" the second user of the project, VISITOR for nobody logged in, or the user name
    user: str
    secret: str

    @property
    def title(self) -> str:
        return {"": "The second user", VISITOR: "A visitor"}.get(self.who, self.who)


class Studio:
    """All reads and writes of the data. One object per process."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript(_SCHEMA)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(cases)")}
            if "retired" not in columns:  # a file from before the column existed
                conn.execute("ALTER TABLE cases ADD COLUMN retired INTEGER NOT NULL DEFAULT 0")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(projects)")}
            for name, kind in (("max_pages", "INTEGER NOT NULL DEFAULT 0"), ("other_user", "TEXT NOT NULL DEFAULT ''"),
                               ("other_secret", "TEXT NOT NULL DEFAULT ''"), ("run_days", "TEXT NOT NULL DEFAULT ''"),
                               ("run_at", "TEXT NOT NULL DEFAULT ''"), ("last_auto", "TEXT NOT NULL DEFAULT ''")):
                if name not in columns:
                    conn.execute(f"ALTER TABLE projects ADD COLUMN {name} {kind}")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(access)")}
            if "who" not in columns:  # from before there were more than two users: one page has a row for each of them now
                conn.execute("ALTER TABLE access RENAME TO access_old")
                conn.execute(re.search(r"CREATE TABLE IF NOT EXISTS access \(.*?\n\);", _SCHEMA, re.S)[0])  # type: ignore[index]
                fields = "id, project_id, url, name, state, reason, marks, data, decision"
                conn.execute(f"INSERT INTO access ({fields}) SELECT {fields} FROM access_old")  # noqa: S608 - fixed names
                conn.execute("DROP TABLE access_old")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
            for name, kind in (("picks", "TEXT NOT NULL DEFAULT ''"), ("auto", "INTEGER NOT NULL DEFAULT 0")):
                if name not in columns:
                    conn.execute(f"ALTER TABLE runs ADD COLUMN {name} {kind}")
            conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema', ?)", (str(SCHEMA_VERSION),))

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=15)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            with conn:
                yield conn

    # ------------------------------------------------------------ settings

    def setting(self, key: str) -> str:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (f"set:{key}",)).fetchone()
        return str(row["value"]) if row else ""

    def set_setting(self, key: str, value: str) -> None:
        with self._conn() as conn:
            conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value", (f"set:{key}", value))

    # ------------------------------------------------------------ projects

    def add_project(self, *, name: str, url: str, description: str, devices: list[str], may_change: bool,
                    login_user: str = "", login_secret: str = "", kind: str = "web") -> Project:
        if kind not in KINDS:
            raise StudioError(f"The kind of app {kind!r} is not known.")
        devices = [d for d in DEVICES if d in devices] or ["desktop"]
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO projects (name, kind, url, description, login_user, login_secret, may_change, devices, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, kind, url, description, login_user, login_secret, int(may_change), json.dumps(devices), now()),
            )
            project_id = int(cur.lastrowid or 0)
        return self.project(project_id)

    def project(self, project_id: int) -> Project:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            raise StudioError("This project does not exist.")
        return _project(row)

    def projects(self) -> list[Project]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM projects ORDER BY id DESC").fetchall()
        return [_project(row) for row in rows]

    def set_project_state(self, project_id: int, state: str, note: str = "") -> None:
        with self._conn() as conn:
            conn.execute("UPDATE projects SET state = ?, note = ? WHERE id = ?", (state, note, project_id))

    def update_project(self, project_id: int, **values: Any) -> None:
        allowed = {"name", "description", "devices", "may_change", "login_user", "login_secret", "max_pages", "other_user", "other_secret",
                   "run_days", "run_at", "last_auto"}
        sets, args = [], []
        for key, value in values.items():
            if key not in allowed:
                raise StudioError(f"{key} cannot be changed.")
            if key == "max_pages" and value not in PAGE_LIMITS:
                raise StudioError("This number of pages is not one of the choices.")
            sets.append(f"{key} = ?")
            args.append(json.dumps(value) if key == "devices" else int(value) if key == "may_change" else value)
        if sets:
            with self._conn() as conn:
                conn.execute(f"UPDATE projects SET {', '.join(sets)} WHERE id = ?", (*args, project_id))  # noqa: S608 - fixed names

    def delete_project(self, project_id: int) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM events WHERE project_id = ?", (project_id,))
            conn.execute("DELETE FROM audits WHERE project_id = ?", (project_id,))
            conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))

    # ------------------------------------------------------- who sees what

    def accounts(self, project_id: int) -> list[Account]:
        """The other users: the second one first."""
        project = self.project(project_id)
        with self._conn() as conn:
            rows = conn.execute("SELECT who, secret FROM accounts WHERE project_id = ? ORDER BY id", (project_id,)).fetchall()
        return ([Account("", project.other_user, project.other_secret)] if project.other_user else []) \
            + [Account(r["who"], "" if r["who"] == VISITOR else r["who"], r["secret"]) for r in rows]

    def add_account(self, project_id: int, who: str, secret: str) -> None:
        if len(self.accounts(project_id)) >= MAX_ACCOUNTS:
            raise StudioError(f"A project has at most {MAX_ACCOUNTS} other users.")
        with self._conn() as conn:
            conn.execute("INSERT INTO accounts (project_id, who, secret) VALUES (?, ?, ?)"
                         " ON CONFLICT (project_id, who) DO UPDATE SET secret = excluded.secret", (project_id, who, secret))

    def remove_account(self, project_id: int, who: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM accounts WHERE project_id = ? AND who = ?", (project_id, who))
            conn.execute("DELETE FROM access WHERE project_id = ? AND who = ? AND who != ''", (project_id, who))

    def access(self, project_id: int) -> list[Seen]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM access WHERE project_id = ? ORDER BY id", (project_id,)).fetchall()
        return [Seen(r["url"], r["name"], r["state"], r["reason"], json.loads(r["marks"]), json.loads(r["data"]), r["decision"], r["id"], r["who"]) for r in rows]

    def save_access(self, project_id: int, rows: list[Seen], who: str = "") -> None:
        """What was found now. Your decisions stay, also for a page that was not found this time."""
        with self._conn() as conn:
            conn.execute("DELETE FROM access WHERE project_id = ? AND who = ? AND decision = ''", (project_id, who))
            conn.executemany("INSERT INTO access (project_id, url, name, state, reason, marks, data, who) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                             " ON CONFLICT (project_id, who, url) DO UPDATE SET name = excluded.name, state = excluded.state, reason = excluded.reason,"
                             " marks = excluded.marks, data = excluded.data",
                             [(project_id, r.url, r.name, r.state, r.reason, json.dumps(r.marks), json.dumps(r.data), who) for r in rows])

    def decide_access(self, project_id: int, decisions: dict[int, str]) -> None:
        with self._conn() as conn:
            conn.executemany("UPDATE access SET decision = ? WHERE id = ? AND project_id = ?",
                             [(decision, row_id, project_id) for row_id, decision in decisions.items() if decision in ("", "private", "shared")])

    # -------------------------------------------------------------- audits

    def add_audit(self, project_id: int, report_id: str, url: str) -> None:
        """A website audit that was started for a project (the report itself is kept by the audit tool)."""
        with self._conn() as conn:
            conn.execute("INSERT INTO audits (project_id, report_id, url, made_at) VALUES (?, ?, ?, ?)", (project_id, report_id, url, now()))

    def audits(self, project_id: int, limit: int = 20) -> list[tuple[str, str, str]]:
        """(report id, address, when) of the newest audits of a project."""
        with self._conn() as conn:
            rows = conn.execute("SELECT report_id, url, made_at FROM audits WHERE project_id = ? ORDER BY id DESC LIMIT ?",
                                (project_id, limit)).fetchall()
        return [(row["report_id"], row["url"], row["made_at"]) for row in rows]

    # --------------------------------------------------------------- pages

    def save_page(self, project_id: int, url: str, title: str, snapshot: dict[str, Any]) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO pages (project_id, url, title, snapshot, seen_at) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT (project_id, url) DO UPDATE SET title = excluded.title, snapshot = excluded.snapshot, seen_at = excluded.seen_at",
                (project_id, url, title, json.dumps(snapshot), now()),
            )

    def pages(self, project_id: int) -> list[tuple[str, str, dict[str, Any]]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT url, title, snapshot FROM pages WHERE project_id = ? ORDER BY id", (project_id,)).fetchall()
        return [(row["url"], row["title"], json.loads(row["snapshot"])) for row in rows]

    def clear_pages(self, project_id: int) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM pages WHERE project_id = ?", (project_id,))

    # --------------------------------------------------------------- cases

    def add_case(self, project_id: int, *, feature: str, title: str, kind: str, priority: str, page_url: str,
                 steps: list[dict[str, Any]], checks: list[dict[str, Any]], expected: str, test_data: str = "",
                 changes_data: bool = False, source: str = "rule") -> Case:
        if kind not in CASE_KINDS or priority not in PRIORITIES:
            raise StudioError("A test case needs a known kind and priority.")
        with self._conn() as conn:
            number = conn.execute("SELECT COALESCE(MAX(number), 0) + 1 FROM cases WHERE project_id = ?", (project_id,)).fetchone()[0]
            cur = conn.execute(
                "INSERT INTO cases (project_id, number, feature, title, kind, priority, page_url, steps, checks, expected,"
                " test_data, changes_data, source, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (project_id, number, feature, title, kind, priority, page_url, json.dumps(steps), json.dumps(checks),
                 expected, test_data, int(changes_data), source, now()),
            )
            case_id = int(cur.lastrowid or 0)
        return self.case(case_id)

    def case(self, case_id: int) -> Case:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
        if row is None:
            raise StudioError("This test case does not exist.")
        return _case(row)

    def cases(self, project_id: int, *, enabled_only: bool = False, retired: bool = False) -> list[Case]:
        """The cases of a project. A retired case (no longer found in the app) is left out unless ``retired``."""
        query = "SELECT * FROM cases WHERE project_id = ?" + (" AND enabled = 1" if enabled_only else "")
        query += "" if retired else " AND retired = 0"
        query += " ORDER BY number"
        with self._conn() as conn:
            rows = conn.execute(query, (project_id,)).fetchall()
        return [_case(row) for row in rows]

    def update_case(self, case_id: int, **values: Any) -> Case:
        allowed = {"title": str, "expected": str, "priority": str, "feature": str, "enabled": bool, "test_data": str}
        sets, args = [], []
        for key, value in values.items():
            if key not in allowed:
                raise StudioError(f"{key} cannot be changed here.")
            if key == "priority" and value not in PRIORITIES:
                raise StudioError("The priority must be high, medium or low.")
            if allowed[key] is str and not str(value).strip():
                raise StudioError("A value cannot be empty.")
            sets.append(f"{key} = ?")
            args.append(int(bool(value)) if allowed[key] is bool else str(value).strip()[:500])
        if sets:
            with self._conn() as conn:
                conn.execute(f"UPDATE cases SET {', '.join(sets)} WHERE id = ?", (*args, case_id))  # noqa: S608 - fixed names
        return self.case(case_id)

    def was_saved(self, case_id: int) -> bool:
        """An earlier run found the data of this case after saving it (see qa.studio.run)."""
        with self._conn() as conn:
            return conn.execute("SELECT 1 FROM results WHERE case_id = ? AND state = 'passed' AND evidence LIKE '%\"saved\": true%' LIMIT 1",
                                (case_id,)).fetchone() is not None

    def save_case(self, project_id: int, *, source: str, feature: str, title: str, kind: str, priority: str, page_url: str,
                  steps: list[dict[str, Any]], checks: list[dict[str, Any]], expected: str, test_data: str = "",
                  changes_data: bool = False) -> tuple[Case, bool]:
        """Add a written case, or update the same case (same source, page and title) of an earlier plan.

        An update keeps the number, the results of old runs, and whether you turned the case off. True: it is new.
        """
        if kind not in CASE_KINDS or priority not in PRIORITIES:
            raise StudioError("A test case needs a known kind and priority.")
        with self._conn() as conn:
            row = conn.execute("SELECT id FROM cases WHERE project_id = ? AND source = ? AND page_url = ? AND title = ?",
                               (project_id, source, page_url, title)).fetchone()
            if row is not None:
                conn.execute("UPDATE cases SET feature = ?, kind = ?, steps = ?, checks = ?, expected = ?, test_data = ?,"
                             " changes_data = ?, retired = 0 WHERE id = ?",
                             (feature, kind, json.dumps(steps), json.dumps(checks), expected, test_data, int(changes_data), row["id"]))
        if row is not None:
            return self.case(int(row["id"])), False
        return self.add_case(project_id, feature=feature, title=title, kind=kind, priority=priority, page_url=page_url, steps=steps,
                             checks=checks, expected=expected, test_data=test_data, changes_data=changes_data, source=source), True

    def retire_cases(self, project_id: int, source: str, keep: set[int]) -> int:
        """Cases of ``source`` that the new plan did not write again: kept for the history, not run any more."""
        with self._conn() as conn:
            ids = [row["id"] for row in conn.execute("SELECT id FROM cases WHERE project_id = ? AND source = ? AND retired = 0",
                                                     (project_id, source)) if row["id"] not in keep]
            conn.executemany("UPDATE cases SET retired = 1 WHERE id = ?", [(i,) for i in ids])
            # No run can close the bugs of such a case any more: a person looks if they are gone.
            conn.executemany("UPDATE bugs SET state = 'retest', updated_at = ? WHERE case_id = ? AND state IN ('new', 'confirmed', 'fixed')",
                             [(now(), i) for i in ids])
        return len(ids)

    def last_picture(self, run_id: int) -> str:
        """The newest picture of a run (the live view shows it between two cases)."""
        with self._conn() as conn:
            row = conn.execute("SELECT steps.picture FROM steps JOIN results ON results.id = steps.result_id"
                               " WHERE results.run_id = ? AND steps.picture != '' ORDER BY steps.id DESC LIMIT 1", (run_id,)).fetchone()
        return str(row["picture"]) if row else ""

    def clear_cases(self, project_id: int, source: str | None = None) -> None:
        with self._conn() as conn:
            if source is None:
                conn.execute("DELETE FROM cases WHERE project_id = ?", (project_id,))
            else:
                conn.execute("DELETE FROM cases WHERE project_id = ? AND source = ?", (project_id, source))

    # ---------------------------------------------------------------- runs

    def add_run(self, project_id: int, devices: list[str], picks: list[tuple[int, str]] | None = None, *, auto: bool = False) -> Run:
        """A new run in the queue. ``picks``: only these tests, as (case id, screen)."""
        with self._conn() as conn:
            number = conn.execute("SELECT COALESCE(MAX(number), 0) + 1 FROM runs WHERE project_id = ?", (project_id,)).fetchone()[0]
            cur = conn.execute(
                "INSERT INTO runs (project_id, number, state, devices, created_at, picks, auto) VALUES (?, ?, 'queued', ?, ?, ?, ?)",
                (project_id, number, json.dumps(devices), now(), json.dumps(picks) if picks else "", int(auto)),
            )
            run_id = int(cur.lastrowid or 0)
        return self.run(run_id)

    def run(self, run_id: int) -> Run:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise StudioError("This run does not exist.")
        return _run(row)

    def runs(self, project_id: int | None = None, limit: int = 50) -> list[Run]:
        with self._conn() as conn:
            if project_id is None:
                rows = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM runs WHERE project_id = ? ORDER BY id DESC LIMIT ?", (project_id, limit)).fetchall()
        return [_run(row) for row in rows]

    def latest(self, project_id: int) -> tuple[Run | None, list[Run], list[Result]]:
        """Where the app stands: the newest run of all tests, the runs of only some tests after it, and the results of
        both together (the newest result of each test and screen)."""
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM runs WHERE project_id = ? AND picks = '' ORDER BY id DESC LIMIT 1", (project_id,)).fetchone()
            if row is None:
                return None, [], []
            full = _run(row)
            again = [_run(r) for r in conn.execute("SELECT * FROM runs WHERE project_id = ? AND id > ? ORDER BY id", (project_id, full.id))]
        found = {(r.case_id, r.device): r for r in self.results(full.id)}
        for run in again:
            found.update({(r.case_id, r.device): r for r in self.results(run.id) if r.state in ("passed", "failed", "blocked")})
        return full, again, list(found.values())

    def close_results(self, run_id: int | None = None, why: str = "Not run: the run ended early.") -> None:
        """Results that will never come, of one run or of every run that has ended: they did not run, and every count says so."""
        with self._conn() as conn:
            conn.execute("UPDATE results SET state = 'skipped', actual = ? WHERE state IN ('waiting', 'running') AND "
                         + ("run_id = ?" if run_id is not None else "run_id IN (SELECT id FROM runs WHERE state NOT IN ('queued', 'running'))"),
                         (why, run_id) if run_id is not None else (why,))

    def set_run_state(self, run_id: int, state: str, note: str = "") -> None:
        column = {"running": "started_at", "done": "ended_at", "stopped": "ended_at", "failed": "ended_at"}.get(state)
        with self._conn() as conn:
            if column:
                conn.execute(f"UPDATE runs SET state = ?, note = ?, {column} = ? WHERE id = ?", (state, note, now(), run_id))  # noqa: S608
            else:
                conn.execute("UPDATE runs SET state = ?, note = ? WHERE id = ?", (state, note, run_id))

    def end_unfinished(self) -> int:
        """At start: runs that were running when the process stopped are marked as stopped."""
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE runs SET state = 'stopped', note = 'The program stopped during the run.', ended_at = ?"
                " WHERE state IN ('queued', 'running')", (now(),))
            conn.execute("UPDATE projects SET state = 'ready', note = '' WHERE state IN ('exploring', 'planning')")
            stopped = cur.rowcount
        self.close_results()
        return stopped

    # ------------------------------------------------------------- results

    def add_result(self, run_id: int, case_id: int, device: str) -> Result:
        with self._conn() as conn:
            cur = conn.execute("INSERT INTO results (run_id, case_id, device, state) VALUES (?, ?, ?, 'waiting')", (run_id, case_id, device))
            result_id = int(cur.lastrowid or 0)
        return self.result(result_id)

    def result(self, result_id: int) -> Result:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM results WHERE id = ?", (result_id,)).fetchone()
        if row is None:
            raise StudioError("This result does not exist.")
        return _result(row)

    def results(self, run_id: int) -> list[Result]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM results WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
        return [_result(row) for row in rows]

    def finish_result(self, result_id: int, state: str, actual: str, ms: int, tries: int,
                      evidence: dict[str, Any] | None = None, bug_id: int | None = None) -> None:
        if state not in RESULT_STATES:
            raise StudioError("A result needs a known state.")
        with self._conn() as conn:
            conn.execute(
                "UPDATE results SET state = ?, actual = ?, ms = ?, tries = ?, evidence = ?, bug_id = ? WHERE id = ?",
                (state, actual, ms, tries, json.dumps(evidence or {}), bug_id, result_id),
            )

    def set_result_state(self, result_id: int, state: str) -> None:
        with self._conn() as conn:
            conn.execute("UPDATE results SET state = ? WHERE id = ?", (state, result_id))

    @staticmethod
    def count(results: list[Result]) -> dict[str, int]:
        found = dict.fromkeys(RESULT_STATES, 0)
        for result in results:
            found[result.state] += 1
        found["total"] = len(results)
        return found

    def counts(self, run_id: int) -> dict[str, int]:
        found = dict.fromkeys(RESULT_STATES, 0)
        with self._conn() as conn:
            for row in conn.execute("SELECT state, COUNT(*) AS n FROM results WHERE run_id = ? GROUP BY state", (run_id,)):
                found[row["state"]] = row["n"]
        found["total"] = sum(found[state] for state in RESULT_STATES)
        return found

    # --------------------------------------------------------------- steps

    def add_step(self, result_id: int, n: int, text: str, state: str, picture: str = "") -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM steps WHERE result_id = ? AND n = ?", (result_id, n))
            conn.execute("INSERT INTO steps (result_id, n, text, state, picture, at) VALUES (?, ?, ?, ?, ?, ?)",
                         (result_id, n, text, state, picture, now()))

    def clear_steps(self, result_id: int) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM steps WHERE result_id = ?", (result_id,))

    def steps(self, result_id: int) -> list[Step]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM steps WHERE result_id = ? ORDER BY n", (result_id,)).fetchall()
        return [Step(**dict(row)) for row in rows]

    # ---------------------------------------------------------------- bugs

    def file_bug(self, project_id: int, *, title: str, severity: str, case_id: int, run_id: int, device: str,
                 expected: str, actual: str, fingerprint: str) -> tuple[Bug, bool]:
        """A new bug, or the open bug with the same fingerprint. True when it is new."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM bugs WHERE project_id = ? AND fingerprint = ? AND state != 'closed' ORDER BY id DESC LIMIT 1",
                (project_id, fingerprint)).fetchone()
            if row is not None:
                conn.execute("UPDATE bugs SET last_run_id = ?, actual = ?, updated_at = ?, state = CASE WHEN state IN ('fixed', 'retest') THEN 'confirmed' ELSE state END WHERE id = ?",
                             (run_id, actual, now(), row["id"]))
                return self._bug(conn, row["id"]), False
            number = conn.execute("SELECT COALESCE(MAX(number), 0) + 1 FROM bugs WHERE project_id = ?", (project_id,)).fetchone()[0]
            cur = conn.execute(
                "INSERT INTO bugs (project_id, number, title, severity, state, case_id, first_run_id, last_run_id, device,"
                " expected, actual, fingerprint, created_at, updated_at) VALUES (?, ?, ?, ?, 'new', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (project_id, number, title, severity, case_id, run_id, run_id, device, expected, actual, fingerprint, now(), now()),
            )
            return self._bug(conn, int(cur.lastrowid or 0)), True

    def close_fixed(self, project_id: int, fingerprint: str, run_id: int) -> Bug | None:
        """A check that failed before passed again: the bug is closed (it was fixed)."""
        with self._conn() as conn:
            row = conn.execute("SELECT id FROM bugs WHERE project_id = ? AND fingerprint = ? AND state != 'closed'",
                               (project_id, fingerprint)).fetchone()
            if row is None:
                return None
            conn.execute("UPDATE bugs SET state = 'closed', last_run_id = ?, updated_at = ? WHERE id = ?", (run_id, now(), row["id"]))
            return self._bug(conn, row["id"])

    @staticmethod
    def _bug(conn: sqlite3.Connection, bug_id: int) -> Bug:
        row = conn.execute("SELECT * FROM bugs WHERE id = ?", (bug_id,)).fetchone()
        if row is None:
            raise StudioError("This bug does not exist.")
        return Bug(**dict(row))

    def bug(self, bug_id: int) -> Bug:
        with self._conn() as conn:
            return self._bug(conn, bug_id)

    def bugs(self, project_id: int | None = None, *, open_only: bool = False) -> list[Bug]:
        query = "SELECT * FROM bugs WHERE 1 = 1"
        args: list[Any] = []
        if project_id is not None:
            query += " AND project_id = ?"
            args.append(project_id)
        if open_only:
            query += " AND state != 'closed'"
        with self._conn() as conn:
            rows = conn.execute(query + " ORDER BY id DESC", args).fetchall()
        return [Bug(**dict(row)) for row in rows]

    def set_bug_state(self, bug_id: int, state: str) -> Bug:
        if state not in BUG_STATES:
            raise StudioError("A bug needs a known state.")
        with self._conn() as conn:
            conn.execute("UPDATE bugs SET state = ?, updated_at = ? WHERE id = ?", (state, now(), bug_id))
            return self._bug(conn, bug_id)

    def bug_result(self, bug_id: int, device: str = "") -> Result | None:
        """The newest result that found this bug (its steps and pictures), on ``device`` when there is one."""
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM results WHERE bug_id = ? ORDER BY device = ? DESC, id DESC LIMIT 1",
                               (bug_id, device)).fetchone()
        return None if row is None else _result(row)

    def bug_devices(self, bug_id: int) -> list[str]:
        with self._conn() as conn:
            rows = conn.execute("SELECT DISTINCT device FROM results WHERE bug_id = ? ORDER BY device", (bug_id,)).fetchall()
        return [str(row["device"]) for row in rows]

    # -------------------------------------------------------------- events

    def say(self, project_id: int, kind: str, text: str, run_id: int | None = None) -> None:
        with self._conn() as conn:
            conn.execute("INSERT INTO events (project_id, run_id, at, kind, text) VALUES (?, ?, ?, ?, ?)",
                         (project_id, run_id, now(), kind, text[:500]))

    def events(self, *, project_id: int | None = None, run_id: int | None = None, after: int = 0, limit: int = 200) -> list[Event]:
        if run_id is not None:
            query, args = "SELECT * FROM events WHERE run_id = ? AND id > ? ORDER BY id LIMIT ?", (run_id, after, limit)
        else:
            query, args = "SELECT * FROM events WHERE project_id = ? AND run_id IS NULL AND id > ? ORDER BY id LIMIT ?", (project_id, after, limit)
        with self._conn() as conn:
            rows = conn.execute(query, args).fetchall()
        return [Event(**dict(row)) for row in rows]


def _project(row: sqlite3.Row) -> Project:
    data = dict(row)
    data["may_change"] = bool(data["may_change"])
    data["devices"] = json.loads(data["devices"])
    return Project(**data)


def _case(row: sqlite3.Row) -> Case:
    data = dict(row)
    data.pop("created_at", None)
    data.pop("retired", None)
    data["steps"] = json.loads(data["steps"])
    data["checks"] = json.loads(data["checks"])
    data["changes_data"] = bool(data["changes_data"])
    data["enabled"] = bool(data["enabled"])
    return Case(**data)


def _run(row: sqlite3.Row) -> Run:
    data = dict(row)
    data["devices"] = json.loads(data["devices"])
    data["picks"] = [(int(case_id), str(device)) for case_id, device in json.loads(data["picks"] or "[]")]
    data["auto"] = bool(data["auto"])
    return Run(**data)


def _result(row: sqlite3.Row) -> Result:
    data = dict(row)
    data["evidence"] = json.loads(data["evidence"] or "{}")
    return Result(**data)
