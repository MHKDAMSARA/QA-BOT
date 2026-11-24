"""Tests for the git hook: what it is, where it goes, and one real push."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from qa import hook, runqueue
from qa.hook import HookError, hook_script, install, remove
from qa.paths import QaPaths
from qa.runqueue import parse_note, register, work_once
from tests.test_checkout import git, make_repo
from tests.test_runqueue import QA_TOML, FakeRun


@pytest.fixture
def paths(tmp_path: Path) -> QaPaths:
    return QaPaths(home=(tmp_path / "qa home").resolve()).ensure()  # a space in the path, like on a real PC


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    folder = tmp_path / "my shop"
    make_repo(folder, {"qa.toml": QA_TOML.format(name="shop"), "a.txt": "one\n"})
    if git(folder, "config", "--get", "--default", "", "core.hooksPath").strip():
        pytest.skip("this machine sets core.hooksPath for every repository")
    return folder.resolve()


def test_the_hook_only_writes_a_note_and_never_starts_the_tool(tmp_path: Path) -> None:
    script = hook_script(tmp_path / "queue", tmp_path / "shop")
    lines = script.splitlines()
    assert lines[0] == "#!/bin/sh" and hook.MARKER in lines[1] and lines[-1] == "exit 0"
    assert "\r" not in script
    code = [line for line in lines if not line.lstrip().startswith("#")]
    for word in ("python", "qa run", "qa work", "-m qa", "curl", "git "):
        assert not any(word in line for line in code), word
    assert f"queue='{(tmp_path / 'queue').resolve().as_posix()}'" in code
    assert f"project='{(tmp_path / 'shop').resolve().as_posix()}'" in code
    assert "        printf '%s\\n' 'qa-note 1'" in code and "        printf 'trigger=%s\\n' 'push'" in code


def test_a_quote_in_a_folder_name_cannot_break_out_of_the_hook(tmp_path: Path) -> None:
    script = hook_script(tmp_path / "queue", tmp_path / "it's; rm -rf ~")
    assert "it'\\''s; rm -rf ~'" in script
    with pytest.raises(HookError, match="cannot be written into a hook"):
        hook_script(tmp_path / "queue", Path(str(tmp_path / "a") + "\nb"))


def test_install_writes_the_hook_and_never_replaces_a_hook_of_somebody_else(repo: Path, paths: QaPaths) -> None:
    written = install(repo, paths.queue)
    assert written == repo / ".git" / "hooks" / "pre-push"
    assert written.read_bytes() == hook_script(paths.queue, repo).encode("utf-8")  # LF line ends, also on Windows
    if os.name != "nt":
        assert written.stat().st_mode & 0o777 == 0o755
    assert install(repo, paths.queue) == written  # its own hook can be written again

    assert remove(repo) == written and not written.exists() and remove(repo) is None

    written.write_text("#!/bin/sh\necho my own hook\n", encoding="utf-8")
    with pytest.raises(HookError, match="did not write"):
        install(repo, paths.queue)
    with pytest.raises(HookError, match="did not write"):
        remove(repo)
    assert written.read_text(encoding="utf-8") == "#!/bin/sh\necho my own hook\n"


def test_no_hook_in_a_shared_hooks_folder_and_none_outside_a_repository(repo: Path, paths: QaPaths, tmp_path: Path) -> None:
    git(repo, "config", "core.hooksPath", str(tmp_path / "shared-hooks"))
    with pytest.raises(HookError, match="core.hooksPath"):
        install(repo, paths.queue)
    assert not (tmp_path / "shared-hooks").exists()
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(HookError, match="is not a git repository"):
        install(plain, paths.queue)


def test_a_real_push_writes_a_note_and_the_worker_runs_it(repo: Path, paths: QaPaths, tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    register(paths, repo)
    install(repo, paths.queue)
    head = git(repo, "rev-parse", "HEAD").strip()

    git(repo, "push", "-q", str(remote), "HEAD:refs/heads/main")
    (note_file,) = runqueue.waiting_notes(paths.queue)
    note = parse_note(note_file.read_text(encoding="utf-8"))
    assert isinstance(note, runqueue.Note), note
    assert (note.commit, note.trigger) == (head, "push") and Path(note.project).resolve() == repo
    assert list(paths.queue.glob("*.tmp")) == []

    run = FakeRun()
    report = work_once(paths, run=run)
    assert run.calls == [(repo, head, "push")] and report.notes_taken == 1 and not report.notes_refused

    # Deleting a branch pushes no commit: there is nothing to test, so no note.
    git(repo, "push", "-q", str(remote), ":refs/heads/main")
    assert runqueue.waiting_notes(paths.queue) == []


def test_a_push_still_works_when_the_queue_folder_is_gone(repo: Path, paths: QaPaths, tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    install(repo, tmp_path / "no-such-folder" / "queue")
    git(repo, "push", "-q", str(remote), "HEAD:refs/heads/main")  # no error: the hook never stops a push
    assert git(remote, "rev-parse", "refs/heads/main").strip() == git(repo, "rev-parse", "HEAD").strip()
