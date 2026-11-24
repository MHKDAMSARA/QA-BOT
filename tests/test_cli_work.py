"""Tests for the commands around runs that start without you: project, hook,
queue, work, backup, restore and clean. One real project is used, with real
runs of the pipeline."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from typer.testing import CliRunner

from qa import hook
from qa.cli import app
from qa.store import Store
from tests.test_checkout import git
from tests.test_e2e import _make_project
from tests.test_notify import FakeNtfy


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = (tmp_path / "qa-home").resolve()
    monkeypatch.setenv("QA_HOME", str(folder))
    return folder


@pytest.fixture
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    _make_project(folder, tmp_path / "counter")
    return folder.resolve()


@pytest.fixture
def ntfy() -> Iterator[FakeNtfy]:
    server = FakeNtfy()
    yield server
    server.stop()


def _qa(*args: str) -> tuple[int, str]:
    outcome = CliRunner().invoke(app, list(args))
    assert "Traceback" not in outcome.output, outcome.output
    return outcome.exit_code, outcome.output


def _actions(home: Path) -> list[str]:
    with Store.open(home / "qa.sqlite") as store:
        return [entry.action for entry in store.audit_entries()]


def test_project_commands(home: Path, project: Path, tmp_path: Path) -> None:
    code, output = _qa("project", "list")
    assert code == 0 and 'No project is registered. Use "qa project add".' in output
    code, output = _qa("project", "add", str(tmp_path / "no-such-folder"))
    assert code == 2 and "Config file not found" in output
    code, output = _qa("project", "add", str(project))
    assert code == 0 and output.strip() == f"Registered: {project}"
    assert _qa("project", "list") == (0, f"{project}\n")
    assert _qa("project", "remove", str(project)) == (0, f"Removed from the list: {project}\n")
    code, output = _qa("project", "remove", str(project))
    assert code == 2 and "is not on the list" in output


def test_hook_commands(home: Path, project: Path) -> None:
    code, shown = _qa("hook", "show", "--project", str(project))
    assert code == 0 and shown.startswith("#!/bin/sh\n") and hook.MARKER in shown
    code, output = _qa("hook", "install", "--project", str(project))
    written = project / ".git" / "hooks" / "pre-push"
    assert code == 0 and f"Hook written: {written}" in output and written.read_text(encoding="utf-8") == shown
    assert _qa("project", "list") == (0, f"{project}\n")  # install also registers the project
    code, output = _qa("hook", "remove", "--project", str(project))
    assert code == 0 and "Hook removed" in output and not written.exists()
    assert _qa("hook", "remove", "--project", str(project)) == (0, "There is no hook to remove.\n")
    written.write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
    code, output = _qa("hook", "install", "--project", str(project))
    assert code == 2 and "did not write" in output and "echo mine" in written.read_text(encoding="utf-8")


def test_a_queued_run_a_nightly_run_and_the_push_message(home: Path, project: Path, ntfy: FakeNtfy) -> None:
    code, output = _qa("queue", "add", "--project", str(project))
    assert code == 2 and 'Use "qa project add" first.' in output
    _qa("project", "add", str(project))
    assert _qa("work") == (0, "The queue is empty. Nothing to do.\n")

    code, output = _qa("queue", "add", "--project", str(project), "--commit", "no-such-commit")
    assert code == 2 and "The commit was not found" in output
    code, output = _qa("queue", "add", "--project", str(project))
    assert code == 0 and output.startswith("Note written: ")
    code, output = _qa("queue", "list")
    assert code == 0 and "1 note(s) wait for the worker." in output

    # The project asks for a push message. The address is in the working folder, not in the commit.
    with (project / "qa.toml").open("a", encoding="utf-8") as handle:
        handle.write(f'[notify]\nntfy_url = "{ntfy.url}"\n')

    head = git(project, "rev-parse", "HEAD").strip()
    code, output = _qa("work")
    assert code == 1, output  # the run found new items
    assert "Notes: 1 taken, 0 refused, 0 already in the queue." in output
    assert f"done    project commit {head[:10]} (push): run 1, " in output and "new item(s)." in output
    assert "Problem" not in output
    (post,) = ntfy.posts
    assert post[0] == "/my-topic" and post[1].startswith("QA run finished: ") and post[1].endswith(" new item(s).")
    assert "project" not in post[1] and head[:10] not in post[1]
    code, output = _qa("report", "--project", str(project))
    assert code == 0 and "run 1" in output.lower()

    # The nightly pass: one run per registered project, then a backup and the clean-up.
    code, output = _qa("work", "--nightly")
    assert code == 0, output  # the same commit again: nothing is new
    assert "Nightly: 1 run(s) were put into the queue." in output
    assert f"done    project commit {head[:10]} (nightly): run 2, 0 new item(s)." in output
    assert "Backup written and checked: " in output and "qa.sqlite" in output
    assert "0 folder(s) with raw tool output, 0 report file(s) and 0 leftover(s) were removed" in output
    assert ntfy.posts[1][1] == "QA run finished: 0 new item(s)."
    backups = sorted((home / "backups").iterdir())
    assert len(backups) == 1 and (backups[0] / "manifest.json").is_file()
    actions = _actions(home)
    for action in ("queue.add", "queue.done", "backup.made", "clean.done"):
        assert action in actions, action

    # A message that cannot be sent is a problem line. The run is not a failed run.
    ntfy.status = 500
    _qa("queue", "add", "--project", str(project))
    code, output = _qa("work")
    assert code == 0 and "Problem: The push message was not sent. The ntfy server refused the message (status 500)." in output


def test_backup_restore_and_clean_commands(home: Path, project: Path, tmp_path: Path) -> None:
    code, output = _qa("backup")
    assert code == 2 and "nothing to back up" in output
    _qa("project", "add", str(project))
    _qa("queue", "add", "--project", str(project))
    _qa("work")

    disk = tmp_path / "other-disk"
    code, output = _qa("backup", "--to", str(disk), "--keep", "3")
    assert code == 0 and f"Backup written and checked: {disk.resolve()}" in output
    (made,) = disk.iterdir()
    code, output = _qa("restore", "--from", str(made), "--check")
    assert code == 0 and output.startswith("The backup is whole: ")
    code, output = _qa("restore", "--from", str(made))
    assert code == 2 and "add --replace" in output
    code, output = _qa("restore", "--from", str(made), "--replace")
    assert code == 0 and f"Restored into {home}." in output and "moved aside: qa.sqlite.before-restore-" in output
    code, output = _qa("report", "--project", str(project))
    assert code == 0 and "run 1" in output.lower()  # the restored store works
    assert _actions(home)[-1] == "backup.restored"
    code, output = _qa("restore", "--from", str(tmp_path / "nothing-here"))
    assert code == 2 and "is not a backup of this tool" in output

    code, output = _qa("clean", "--dry-run")
    assert code == 0 and "would be removed" in output
    code, output = _qa("clean", "--out-days", "1", "--report-days", "1")
    assert code == 0 and "were removed" in output and "clean.done" in _actions(home)


def test_scope_commands_and_the_scope_file_in_a_backup(home: Path, project: Path, tmp_path: Path) -> None:
    code, output = _qa("scope", "show", "--project", str(project))
    assert code == 2 and 'Use "qa scope init"' in output
    code, output = _qa("scope", "init", "--project", str(project))
    (scope_file,) = (home / "scope").iterdir()
    assert code == 0 and f"Created {scope_file}." in output and "Never a production system." in output
    code, output = _qa("scope", "init", "--project", str(project))
    assert code == 2 and "already exists" in output
    code, output = _qa("scope", "show", "--project", str(project))
    assert code == 0 and f"Scope file: {scope_file}" in output
    assert "Environment: test" in output and "target http://127.0.0.1:8000 (this machine)" in output
    assert "limits: 5 request(s) per second, 500 per run" in output and "deny list: empty" in output

    scope_file.write_text('environment = "production"\n[[target]]\nbase_url = "http://127.0.0.1"\n', encoding="utf-8")
    code, output = _qa("scope", "show", "--project", str(project))
    assert code == 2 and "names production" in output

    # The scope file is yours, so it is in a backup.
    _qa("project", "add", str(project))
    _qa("queue", "add", "--project", str(project))
    _qa("work")
    code, output = _qa("backup", "--to", str(tmp_path / "disk"))
    assert code == 0 and f"scope/{scope_file.name}" in output


def test_auto_does_everything_for_one_project(home: Path, project: Path) -> None:
    (project / "qa.toml").unlink()  # a project that the tool has never seen
    code, output = _qa("auto", str(project))
    # The template asks for the container sandbox. The tool never turns it off by itself.
    assert code == 2 and "Step 1: settings written" in output
    (project / "qa.toml").unlink()
    code, output = _qa("auto", str(project), "--no-sandbox")
    assert code in (0, 1), output
    written = (project / "qa.toml").read_text(encoding="utf-8")
    assert 'backend = "none"' in written and "never shown or kept.\nenabled = true" in written  # the code audit is on
    assert "Step 2: the project is on the list" in output and "Step 4: the report: " in output
    assert _qa("project", "list") == (0, f"{project}\n")
    code, output = _qa("auto", str(project))
    assert "Step 1: settings found" in output and "Step 4: the report: " in output


def test_help_shows_the_new_commands() -> None:
    code, output = _qa("--help")
    assert code == 0
    for name in ("work", "backup", "restore", "clean", "project", "hook", "queue", "scope"):
        assert name in output
