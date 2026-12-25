"""Tests for backup, restore, and the rule for old files."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from qa import backup, runqueue
from qa.backup import BackupError, check_backup, clean_old, make_backup, restore_backup
from qa.models import ReviewChoice, TestOutcome
from qa.paths import QaPaths
from qa.store import Store
from tests.history_helpers import add_run, finding, fingerprint, result

NOW = datetime(2026, 11, 24, 3, 0, 0, tzinfo=UTC)


@pytest.fixture
def paths(tmp_path: Path) -> QaPaths:
    """A tool folder with a store, a model log, a test set and a list of projects."""
    paths = QaPaths(home=(tmp_path / "home").resolve()).ensure()
    with Store.open(paths.store) as store:
        add_run(store, results=[result("bad", TestOutcome.FAILED)], findings=[finding("rule-1")])
        store.add_review_decision("demo", fingerprint("rule-1"), ReviewChoice.REJECT, "false-positive")
    with closing(sqlite3.connect(paths.llm_log)) as conn, conn:
        conn.execute("CREATE TABLE calls (id INTEGER PRIMARY KEY, answer TEXT)")
        conn.execute("INSERT INTO calls (answer) VALUES ('an answer of the model')")
    (paths.evals / "demo-1234.toml").write_text("pass_mark = 0.8\n", encoding="utf-8")
    (paths.evals / "notes.txt").write_text("not a test set\n", encoding="utf-8")
    runqueue.registry_file(paths).write_text('{"version": 1, "projects": ["/code/demo"]}\n', encoding="utf-8")
    return paths


def _decisions(store_file: Path) -> dict[str, str]:
    with Store.open(store_file) as store:
        return {key: value.reason for key, value in store.review_decisions("demo").items()}


# ---- backup ----------------------------------------------------------------


def test_a_backup_holds_the_store_the_log_the_test_sets_and_the_project_list(paths: QaPaths) -> None:
    info = make_backup(paths, now=NOW)
    folder = Path(info.folder)
    assert folder == backup.default_backups(paths) / "qa-backup-20261124T030000Z"
    assert sorted(info.files) == ["evals/demo-1234.toml", "llm.sqlite", "projects.json", "qa.sqlite"]
    assert sorted(item.name for item in folder.iterdir()) == ["evals", "llm.sqlite", "manifest.json", "projects.json", "qa.sqlite"]
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["made_at"] == "2026-11-24T03:00:00Z" and set(manifest["files"]) == set(info.files)
    assert all(len(facts["sha256"]) == 64 and facts["bytes"] > 0 for facts in manifest["files"].values())
    # The copy of the store is one whole file with the same data. (A copy of it is opened: opening changes a file.)
    copy = folder.parent / "opened-copy.sqlite"
    shutil.copyfile(folder / "qa.sqlite", copy)
    assert _decisions(copy) == {fingerprint("rule-1"): "false-positive"}
    assert not (folder / "qa.sqlite-wal").exists()
    assert check_backup(folder).files == info.files
    assert "Backup written and checked:" in backup.render_backup(info)


def test_a_backup_is_whole_also_while_the_store_is_in_use(paths: QaPaths) -> None:
    with Store.open(paths.store) as store:
        add_run(store, results=[result("another")])
        info = make_backup(paths, now=NOW)  # the store is still open here
    copy = Path(info.folder).parent / "opened-copy.sqlite"
    shutil.copyfile(Path(info.folder) / "qa.sqlite", copy)
    with Store.open(copy) as store:
        assert len(store.runs_of_project("demo")) == 2


@pytest.mark.skipif(os.name == "nt", reason="Windows has no file mode for the owner only")
def test_only_the_owner_can_read_a_backup(paths: QaPaths) -> None:
    folder = Path(make_backup(paths, now=NOW).folder)
    assert folder.stat().st_mode & 0o777 == 0o700
    assert all(item.stat().st_mode & 0o777 == 0o600 for item in folder.rglob("*") if item.is_file() and item.name != "manifest.json")


def test_without_a_store_there_is_nothing_to_back_up(tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="nothing to back up"):
        make_backup(QaPaths(home=tmp_path / "empty"))
    assert not (tmp_path / "empty" / "backups").exists()


def test_only_the_newest_backups_are_kept_and_nothing_else_is_removed(paths: QaPaths, tmp_path: Path) -> None:
    root = tmp_path / "other-disk"
    (root / "qa-backup-holiday-photos").mkdir(parents=True)  # not made by the tool
    (root / "qa-backup-20200101T000000Z").mkdir()  # the right name, but no list of files: not a backup
    (root / "my-file.txt").write_text("keep me\n", encoding="utf-8")
    names = []
    for day in range(4):
        info = make_backup(paths, root, keep=2, now=NOW + timedelta(days=day))
        names.append(Path(info.folder).name)
    assert info.removed == [names[1]]
    left = sorted(item.name for item in root.iterdir())
    assert left == sorted(["my-file.txt", "qa-backup-20200101T000000Z", "qa-backup-holiday-photos", names[2], names[3]])
    with pytest.raises(BackupError, match="already there"):
        make_backup(paths, root, now=NOW + timedelta(days=3))


def test_a_changed_or_broken_backup_is_found(paths: QaPaths, tmp_path: Path) -> None:
    def fresh(day: int) -> Path:
        return Path(make_backup(paths, tmp_path / "b", now=NOW + timedelta(days=day)).folder)

    changed = fresh(0)
    with (changed / "evals" / "demo-1234.toml").open("a", encoding="utf-8") as handle:
        handle.write("pass_mark = 0.1\n")
    with pytest.raises(BackupError, match="was changed after the backup was made"):
        check_backup(changed)

    missing = fresh(1)
    (missing / "llm.sqlite").unlink()
    with pytest.raises(BackupError, match="is missing"):
        check_backup(missing)

    outside = fresh(2)
    manifest = json.loads((outside / "manifest.json").read_text(encoding="utf-8"))
    manifest["files"]["../../home/qa.sqlite"] = {"bytes": 1, "sha256": "0" * 64}
    (outside / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(BackupError, match="is not valid"):
        check_backup(outside)

    with pytest.raises(BackupError, match="is not a backup of this tool"):
        check_backup(tmp_path / "b")
    (tmp_path / "b" / "manifest.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(BackupError, match="cannot be read"):
        check_backup(tmp_path / "b")


# ---- restore ---------------------------------------------------------------


def test_a_backup_can_be_restored_into_an_empty_tool_folder(paths: QaPaths, tmp_path: Path) -> None:
    folder = Path(make_backup(paths, tmp_path / "backups", now=NOW).folder)
    new = QaPaths(home=(tmp_path / "new-machine").resolve())
    assert restore_backup(new, folder) == []
    assert _decisions(new.store) == {fingerprint("rule-1"): "false-positive"}
    assert (new.evals / "demo-1234.toml").read_text(encoding="utf-8") == "pass_mark = 0.8\n"
    assert runqueue.registered(new) == [Path("/code/demo")]
    with closing(sqlite3.connect(new.llm_log)) as conn:
        assert conn.execute("SELECT answer FROM calls").fetchone()[0] == "an answer of the model"
    check_backup(folder)  # the backup itself was not changed by the restore


def test_a_restore_never_deletes_what_is_there(paths: QaPaths, tmp_path: Path) -> None:
    folder = Path(make_backup(paths, tmp_path / "backups", now=NOW).folder)
    with Store.open(paths.store) as store:  # work that was done after the backup
        store.add_review_decision("demo", fingerprint("rule-1"), ReviewChoice.LATER)
    with pytest.raises(BackupError, match="add --replace"):
        restore_backup(paths, folder)
    assert _decisions(paths.store) == {fingerprint("rule-1"): ""}  # nothing was touched

    moved = restore_backup(paths, folder, replace=True)
    assert _decisions(paths.store) == {fingerprint("rule-1"): "false-positive"}
    names = sorted(path.name.split(".before-restore-")[0] for path in moved)
    assert names == ["demo-1234.toml", "llm.sqlite", "projects.json", "qa.sqlite"]
    assert all(path.exists() and ".before-restore-" in path.name for path in moved)
    # The store of before is whole, with the newer decision in it.
    aside = next(path for path in moved if path.name.startswith("qa.sqlite"))
    assert _decisions(aside) == {fingerprint("rule-1"): ""}


def test_no_restore_while_the_worker_runs_and_none_from_a_broken_backup(paths: QaPaths, tmp_path: Path) -> None:
    folder = Path(make_backup(paths, tmp_path / "backups", now=NOW).folder)
    with runqueue.single_instance(paths.home / runqueue.LOCK_NAME) as free:
        assert free
        with pytest.raises(BackupError, match='"qa work" is running'):
            restore_backup(paths, folder, replace=True)
    (folder / "qa.sqlite").write_bytes(b"this is not a database")
    with pytest.raises(BackupError):
        restore_backup(paths, folder, replace=True)
    assert _decisions(paths.store) == {fingerprint("rule-1"): "false-positive"}


# ---- the rule for old files ------------------------------------------------


def _old(path: Path, days: int) -> None:
    stamp = (NOW - timedelta(days=days)).timestamp()
    os.utime(path, (stamp, stamp))


def _run_folder(root: Path, days: int) -> Path:
    folder = root / f"{NOW - timedelta(days=days):%Y%m%dT%H%M%SZ}-0a1b2c3d"
    folder.mkdir(parents=True)
    (folder / "pytest.txt").write_text("raw output\n" * 100, encoding="utf-8")
    return folder


def test_old_files_are_removed_by_the_rule_and_the_store_never(paths: QaPaths) -> None:
    old_out, new_out = _run_folder(paths.out, 31), _run_folder(paths.out, 29)
    (paths.out / "my-notes").mkdir()  # not a folder of a run
    dead_copy, live_copy = _run_folder(paths.work, 2), _run_folder(paths.work, 0)
    files = {
        "run-1.md": 400, "run-1.html": 400, "run-2.md": 10, "latest.md": 400, "holiday.md": 400,
    }  # fmt: skip
    for name, days in files.items():
        (paths.reports / name).write_text("a report\n", encoding="utf-8")
        _old(paths.reports / name, days)
    queue = {"half.tmp": 2, "fresh.tmp": 0, "bad.note.rejected": 40, "new.note.rejected": 5, "waiting.note": 90}
    for name, days in queue.items():
        (paths.queue / name).write_text("x\n", encoding="utf-8")
        _old(paths.queue / name, days)
    store_bytes = paths.store.read_bytes()

    planned = clean_old(paths, now=NOW, dry_run=True)
    assert (planned.out_folders, planned.report_files, planned.leftovers) == (1, 2, 3) and planned.freed_bytes > 1000
    assert old_out.exists() and (paths.reports / "run-1.md").exists()  # a dry run removes nothing
    assert "would be removed" in backup.render_clean(planned)

    done = clean_old(paths, now=NOW)
    assert (done.out_folders, done.report_files, done.leftovers) == (1, 2, 3) and not done.problems
    assert not old_out.exists() and new_out.exists() and (paths.out / "my-notes").exists()
    assert not dead_copy.exists() and live_copy.exists()
    assert sorted(item.name for item in paths.reports.iterdir()) == ["holiday.md", "latest.md", "run-2.md"]
    assert sorted(item.name for item in paths.queue.iterdir()) == ["fresh.tmp", "new.note.rejected", "waiting.note"]
    assert paths.store.read_bytes() == store_bytes and (paths.evals / "demo-1234.toml").exists()
    assert "1 folder(s) with raw tool output, 2 report file(s) and 3 leftover(s) were removed" in backup.render_clean(done)
    again = clean_old(paths, now=NOW)
    assert (again.out_folders, again.report_files, again.leftovers, again.freed_bytes) == (0, 0, 0, 0)


def test_the_days_can_be_changed(paths: QaPaths) -> None:
    week_old = _run_folder(paths.out, 8)
    assert clean_old(paths, now=NOW).out_folders == 0
    assert clean_old(paths, out_days=7, now=NOW).out_folders == 1 and not week_old.exists()


def test_the_projects_and_bugs_of_the_hub_are_in_it_and_come_back(tmp_path: Path) -> None:
    from qa.studio.db import Studio

    home = QaPaths(home=tmp_path / "hub")  # only the hub was used: there is no qa.sqlite
    project = Studio(home.home / "studio" / "studio.sqlite").add_project(
        name="Shop", url="http://x/", description="", devices=["phone"], may_change=False)
    shot = home.home / "studio" / "shots" / "1" / "1-1.jpg"
    shot.parent.mkdir(parents=True)
    shot.write_bytes(b"picture")
    small = make_backup(home, tmp_path / "small")
    assert list(small.files) == ["studio/studio.sqlite"]
    full = make_backup(home, tmp_path / "full", pictures=True)
    assert "studio/shots/1/1-1.jpg" in full.files
    empty = QaPaths(home=tmp_path / "new")
    restore_backup(empty, Path(full.folder))
    assert Studio(empty.home / "studio" / "studio.sqlite").project(project.id).name == "Shop"
    assert (empty.home / "studio" / "shots" / "1" / "1-1.jpg").read_bytes() == b"picture"
    with pytest.raises(BackupError, match="already"):
        restore_backup(empty, Path(full.folder))
