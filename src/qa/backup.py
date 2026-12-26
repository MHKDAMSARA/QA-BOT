"""Backup, restore, and the rule for old files.

PLAN.md, section 7, Phase 1: "A rule for how long to keep old files, and a
backup of the SQLite file. It holds your review decisions and your private
test set. Test once that you can restore it."

What a backup holds:

* ``qa.sqlite``: the store (runs, findings, your decisions, the audit log),
* ``llm.sqlite``: the log of the model calls, if there is one,
* ``studio/studio.sqlite``: the hub's projects, test cases, runs and bugs. The passwords of
  the test accounts and of the messages are taken out, unless you ask for them,
* ``studio/shots/``: the pictures of the runs, only when you ask for them (they are big),
* ``evals/``: your private test sets,
* ``scope/``: your scope files (which systems may get requests),
* ``projects.json``: the list of projects for queued and nightly runs.

The code index, the reports and the raw tool output are not in it: they
can be made again. A backup holds pieces of your code and your findings.
Protect it like the tool folder (PLAN.md, section 9, rule 13).

A backup in the tool folder itself helps after a broken file or a wrong
step. It does not help when the disk is lost: for that, give another
disk with ``--to``.

Nothing is ever deleted by a restore: the files that are there are moved
aside first.

The rule for old files (``clean_old``): raw tool output is kept 30 days
and report files 365 days. The store is never made smaller: a finding and
an entry of the audit log are never removed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, Field

from qa import __version__
from qa.paths import QaPaths
from qa.runqueue import LOCK_NAME, REGISTRY_NAME, REJECTED_SUFFIX, single_instance

BACKUPS_NAME = "backups"
PREFIX = "qa-backup-"
MANIFEST = "manifest.json"
DEFAULT_KEEP = 7
OUT_DAYS = 30  # raw tool output: it is not masked, so it is not kept long
REPORT_DAYS = 365
LEFTOVER_DAYS = 1  # half-done files of a run or a note that was never finished
_STUDIO = "studio/studio.sqlite"
_SHOTS = "studio/shots"
_DATABASES = ("qa.sqlite", "llm.sqlite", _STUDIO)
_FILE_MODE = 0o600
_STAMP = "%Y%m%dT%H%M%SZ"
_BACKUP_NAME = re.compile(r"qa-backup-(\d{8}T\d{6}Z)")
_RUN_FOLDER = re.compile(r"(\d{8}T\d{6}Z)-[0-9a-f]{8}")
_REPORT_FILE = re.compile(r"run-\d+\.(md|html)")


class BackupError(Exception):
    """The backup or the restore cannot be done. The text is one simple sentence."""


class BackupInfo(BaseModel):
    folder: str
    made_at: str
    tool_version: str = ""
    files: dict[str, int] = Field(default_factory=dict)  # name -> size in bytes
    removed: list[str] = Field(default_factory=list)  # old backups that were removed
    passwords: bool = False  # the passwords of the test accounts are in it


class CleanReport(BaseModel):
    dry_run: bool = False
    out_folders: int = 0
    report_files: int = 0
    leftovers: int = 0
    freed_bytes: int = 0
    problems: list[str] = Field(default_factory=list)


def default_backups(paths: QaPaths) -> Path:
    return paths.home / BACKUPS_NAME


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _private_file(path: Path) -> None:
    os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, _FILE_MODE))


def _check_database(path: Path) -> None:
    """Raise BackupError unless SQLite says the file is whole."""
    try:
        with closing(sqlite3.connect(path)) as conn:
            answer = conn.execute("PRAGMA integrity_check").fetchone()
    except sqlite3.Error:
        raise BackupError(f"This file is not a whole SQLite file: {path}") from None
    if answer is None or answer[0] != "ok":
        raise BackupError(f"SQLite found damage in this file: {path}")


def _copy_database(source: Path, target: Path) -> None:
    """A copy that is whole also when another program writes to the source."""
    _private_file(target)
    try:
        with closing(sqlite3.connect(source, timeout=30.0)) as src, closing(sqlite3.connect(target)) as dst:
            src.backup(dst)
            # One file, with no side files next to it.
            dst.execute("PRAGMA journal_mode=DELETE")
    except sqlite3.Error:
        raise BackupError(f"The file could not be copied: {source}") from None
    _check_database(target)


_SECRETS = (("projects", "id", ("login_secret", "other_secret")), ("accounts", "id", ("secret",)))
_MESSAGES = "set:messages"  # the bot token and the mail password, see qa.studio.message


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _take_secrets_out(path: Path) -> None:
    """Only in the copy. The file is written again, so that no old page still holds them."""
    try:
        with closing(sqlite3.connect(path)) as conn:
            for table, _key, names in _SECRETS:
                for name in _columns(conn, table) & set(names):
                    conn.execute(f"UPDATE {table} SET {name} = ''")  # noqa: S608 - fixed names
            if _columns(conn, "meta"):
                conn.execute("DELETE FROM meta WHERE key = ?", (_MESSAGES,))
            conn.commit()
            conn.execute("VACUUM")
    except sqlite3.Error:
        raise BackupError("The passwords could not be taken out of the backup, so no backup was made.") from None


def _keep_secrets(old: Path, new: Path) -> None:
    """After a restore in the same tool folder: a password that the backup does not hold comes from the file of before."""
    try:
        with closing(sqlite3.connect(new)) as conn:
            conn.execute("ATTACH DATABASE ? AS old", (str(old),))
            for table, same, names in (("projects", ("id", "url", "login_user"), ("login_secret",)), ("projects", ("id", "url", "other_user"), ("other_secret",)),
                                       ("accounts", ("project_id", "who"), ("secret",))):
                there = {row[1] for row in conn.execute(f"PRAGMA old.table_info({table})")}
                if not {*same, *names} <= there & _columns(conn, table):
                    continue
                match = " AND ".join(f"o.{key} = {table}.{key}" for key in same)
                for name in names:
                    conn.execute(f"UPDATE {table} SET {name} = COALESCE((SELECT o.{name} FROM old.{table} AS o WHERE {match}), '') WHERE {name} = ''")  # noqa: S608
            if conn.execute("SELECT 1 FROM old.sqlite_master WHERE name = 'meta'").fetchone():
                conn.execute("INSERT OR IGNORE INTO meta SELECT key, value FROM old.meta WHERE key = ?", (_MESSAGES,))
            conn.commit()
    except sqlite3.Error:
        pass  # the file of before was broken: the passwords are typed in again


def _backup_folders(root: Path) -> list[Path]:
    """The backups in this folder, oldest first. Only folders that this tool made."""
    try:
        found = [
            item
            for item in root.iterdir()
            if _BACKUP_NAME.fullmatch(item.name) and item.is_dir() and not item.is_symlink() and (item / MANIFEST).is_file()
        ]
    except OSError:
        return []
    return sorted(found, key=lambda item: item.name)


def newest_backup(root: Path) -> Path | None:
    """The newest backup in a folder, or None."""
    found = _backup_folders(root)
    return found[-1] if found else None


def make_backup(
    paths: QaPaths, dest_root: Path | None = None, keep: int = DEFAULT_KEEP, now: datetime | None = None,
    pictures: bool = False, passwords: bool = False,
) -> BackupInfo:
    """Write one new backup, check it, and remove the oldest ones over ``keep``."""
    if not paths.store.is_file() and not (paths.home / _STUDIO).is_file():
        raise BackupError('There is no store yet, so there is nothing to back up. Use "qa run" first.')
    root = (dest_root if dest_root is not None else default_backups(paths)).resolve()
    made_at = now if now is not None else datetime.now(UTC)
    folder = root / f"{PREFIX}{made_at:{_STAMP}}"
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder.mkdir(mode=0o700)
    except FileExistsError:
        raise BackupError(f"A backup of this second is already there: {folder}. Try again.") from None
    except OSError:
        raise BackupError(f"The backup folder cannot be made: {folder}") from None
    files: dict[str, int] = {}
    hashes: dict[str, str] = {}
    try:
        for name in _DATABASES:
            source = paths.home / name
            if source.is_file():
                (folder / name).parent.mkdir(mode=0o700, exist_ok=True)
                _copy_database(source, folder / name)
                if name == _STUDIO and not passwords:
                    _take_secrets_out(folder / name)
        shots = paths.home / _SHOTS
        if pictures and shots.is_dir():
            for item in sorted(shots.rglob("*")):
                if item.is_file() and not item.is_symlink():
                    target = folder / _SHOTS / item.relative_to(shots)
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    shutil.copyfile(item, target)
        registry = paths.home / REGISTRY_NAME
        if registry.is_file():
            shutil.copyfile(registry, folder / REGISTRY_NAME)
        for source_dir in (paths.evals, paths.scopes):  # your own files: test sets and scope files
            if not source_dir.is_dir():
                continue
            own = sorted(item for item in source_dir.iterdir() if item.is_file() and item.suffix == ".toml")
            if own:
                (folder / source_dir.name).mkdir(mode=0o700)
            for item in own:
                shutil.copyfile(item, folder / source_dir.name / item.name)
        for item in sorted(folder.rglob("*")):
            if item.is_file():
                name = item.relative_to(folder).as_posix()
                files[name] = item.stat().st_size
                hashes[name] = _sha256(item)
                if os.name != "nt":
                    item.chmod(_FILE_MODE)
        manifest = {
            "version": 1,
            "made_at": made_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tool_version": __version__,
            "files": {name: {"bytes": files[name], "sha256": hashes[name]} for name in files},
        }
        (folder / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    except (OSError, BackupError) as err:
        shutil.rmtree(folder, ignore_errors=True)  # no half backup is left behind
        if isinstance(err, BackupError):
            raise
        raise BackupError(f"The backup could not be written into {root}") from None
    removed: list[str] = []
    if keep > 0:
        for old in _backup_folders(root)[:-keep]:
            shutil.rmtree(old, ignore_errors=True)
            removed.append(old.name)
    return BackupInfo(
        folder=str(folder),
        made_at=manifest["made_at"],
        tool_version=__version__,
        files=files,
        removed=removed,
        passwords=passwords,
    )


def check_backup(folder: Path) -> BackupInfo:
    """Check that a backup is whole: every file is there, has its hash, and SQLite can read it."""
    folder = folder.resolve()
    try:
        manifest = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
        listed = manifest["files"]
        if not isinstance(listed, dict) or not {"qa.sqlite", _STUDIO} & set(listed):
            raise KeyError("files")
    except FileNotFoundError:
        raise BackupError(f"This folder is not a backup of this tool: {folder}") from None
    except (OSError, ValueError, KeyError, TypeError):
        raise BackupError(f"The list of files of this backup cannot be read: {folder / MANIFEST}") from None
    files: dict[str, int] = {}
    for name, facts in listed.items():
        path = folder / name
        # A name from the list must stay inside the backup folder.
        if not isinstance(name, str) or not isinstance(facts, dict) or not path.resolve().is_relative_to(folder):
            raise BackupError(f"The list of files of this backup is not valid: {folder / MANIFEST}")
        if not path.is_file() or path.is_symlink():
            raise BackupError(f"A file of this backup is missing: {path}")
        if _sha256(path) != facts.get("sha256"):
            raise BackupError(f"A file of this backup was changed after the backup was made: {path}")
        if name in _DATABASES:
            _check_database(path)
        files[name] = path.stat().st_size
    return BackupInfo(
        folder=str(folder),
        made_at=str(manifest.get("made_at", "")),
        tool_version=str(manifest.get("tool_version", "")),
        files=files,
    )


def _move_aside(path: Path, stamp: str) -> Path:
    target = path.with_name(f"{path.name}.before-restore-{stamp}")
    os.replace(path, target)
    return target


def _settle(path: Path) -> None:
    """Bring everything of a live SQLite file into the one main file."""
    try:
        with closing(sqlite3.connect(path, timeout=30.0)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        pass  # a damaged file is moved aside as it is


def restore_backup(paths: QaPaths, folder: Path, replace: bool = False) -> list[Path]:
    """Put the files of a backup into the tool folder.

    Files that are there now are moved aside, never deleted. Without
    ``replace`` nothing is done when a store exists. Returns the files
    that were moved aside.
    """
    info = check_backup(folder)
    folder = Path(info.folder)
    there = next((p for p in (paths.store, paths.home / _STUDIO) if p.exists()), None)
    if there is not None and not replace:
        raise BackupError(
            f"There is a store already: {there}. To put the backup in its place, add --replace. "
            "The files that are there now are then moved aside, not deleted."
        )
    paths.ensure()
    stamp = f"{datetime.now(UTC):{_STAMP}}"
    moved: list[Path] = []
    with single_instance(paths.home / LOCK_NAME) as free:
        if not free:
            raise BackupError('"qa work" is running. Wait until it has ended, then restore.')
        try:
            for name in info.files:
                target = paths.home / name
                before: Path | None = None
                if target.exists():
                    if name in _DATABASES:
                        _settle(target)
                    before = _move_aside(target, stamp)
                    moved.append(before)
                    for suffix in ("-wal", "-shm"):
                        side = Path(str(target) + suffix)
                        if side.exists():
                            moved.append(_move_aside(side, stamp))
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                shutil.copyfile(folder / name, target)
                if name == _STUDIO and before is not None:
                    _keep_secrets(before, target)
                if os.name != "nt":
                    target.chmod(_FILE_MODE)
        except OSError:
            raise BackupError(
                f"The restore stopped in the middle. The files that were moved aside end with before-restore-{stamp}."
            ) from None
    return moved


# --------------------------------------------------------------------------
# The rule for old files
# --------------------------------------------------------------------------


def _size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def _stamp_age(name: str, pattern: re.Pattern[str], now: datetime) -> timedelta | None:
    found = pattern.fullmatch(name)
    if found is None:
        return None
    try:
        return now - datetime.strptime(found.group(1), _STAMP).replace(tzinfo=UTC)
    except ValueError:
        return None


def _file_age(path: Path, now: datetime) -> timedelta:
    return now - datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)


def clean_old(
    paths: QaPaths,
    out_days: int = OUT_DAYS,
    report_days: int = REPORT_DAYS,
    now: datetime | None = None,
    dry_run: bool = False,
) -> CleanReport:
    """Remove old files by the rule. Only files that this tool made, and never the store.

    * ``out/``: the raw output of a run, older than ``out_days``,
    * ``reports/``: ``run-<id>`` files older than ``report_days`` (never ``latest``),
    * leftovers older than one day: the clean copy of a run that died,
      a half-written note, and notes that were refused long ago.
    """
    now = now if now is not None else datetime.now(UTC)
    report = CleanReport(dry_run=dry_run)

    def remove(path: Path, kind: str) -> None:
        try:
            size = _size(path)
            if not dry_run:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()
        except OSError:
            report.problems.append(f"This could not be removed: {path}")
            return
        report.freed_bytes += size
        setattr(report, kind, getattr(report, kind) + 1)

    def entries(folder: Path) -> list[Path]:
        try:
            return sorted(folder.iterdir())
        except OSError:
            return []

    for item in entries(paths.out):
        age = _stamp_age(item.name, _RUN_FOLDER, now)
        if age is not None and item.is_dir() and not item.is_symlink() and age > timedelta(days=out_days):
            remove(item, "out_folders")
    for item in entries(paths.reports):
        if _REPORT_FILE.fullmatch(item.name) and item.is_file() and _file_age(item, now) > timedelta(days=report_days):
            remove(item, "report_files")
    leftover = timedelta(days=LEFTOVER_DAYS)
    for item in entries(paths.work):
        age = _stamp_age(item.name, _RUN_FOLDER, now)
        if age is not None and item.is_dir() and not item.is_symlink() and age > leftover:
            remove(item, "leftovers")
    for item in entries(paths.queue):
        if not item.is_file() or item.is_symlink():
            continue
        if item.name.endswith(".tmp") and _file_age(item, now) > leftover:
            remove(item, "leftovers")
        elif item.name.endswith(REJECTED_SUFFIX) and _file_age(item, now) > timedelta(days=out_days):
            remove(item, "leftovers")
    return report


def _megabytes(size: int) -> str:
    return f"{size / 1_000_000:.1f} MB"


def render_backup(info: BackupInfo) -> str:
    lines = [f"Backup written and checked: {info.folder}"]
    shots = [size for name, size in info.files.items() if name.startswith(_SHOTS + "/")]
    lines += [f"  {name} ({_megabytes(size)})" for name, size in info.files.items() if not name.startswith(_SHOTS + "/")]
    if shots:
        lines.append(f"  {_SHOTS}/: {len(shots)} picture(s) ({_megabytes(sum(shots))})")
    if _STUDIO in info.files:
        lines.append("It holds the passwords of your test accounts: keep the folder private." if info.passwords else
                     "The passwords of the test accounts and of the messages are not in it. (--with-passwords copies them too.)")
    if info.removed:
        lines.append(f"{len(info.removed)} old backup(s) were removed: {', '.join(info.removed)}")
    return "\n".join(lines) + "\n"


def render_clean(report: CleanReport) -> str:
    word = "would be removed" if report.dry_run else "were removed"
    lines = [
        f"{report.out_folders} folder(s) with raw tool output, {report.report_files} report file(s) and "
        f"{report.leftovers} leftover(s) {word} ({_megabytes(report.freed_bytes)})."
    ]
    lines += [f"Problem: {text}" for text in report.problems]
    return "\n".join(lines) + "\n"
