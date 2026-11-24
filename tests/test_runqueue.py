"""Tests for the queue and the worker: notes, registered projects, one pass of "qa work"."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from qa import runqueue
from qa.models import JobNeeds, JobStatus, Profile, RunCounts, RunStatus
from qa.paths import QaPaths
from qa.pipeline import EXIT_FAILED, EXIT_NEW_FINDINGS, EXIT_OK, PipelineResult
from qa.runqueue import QueueError, parse_note, register, registered, unregister, work_once, write_note
from qa.store import Store
from tests.test_checkout import git, make_repo

QA_TOML = '[project]\nname = "{name}"\n[sandbox]\nbackend = "none"\n'
SHA = "a" * 40


def _project(folder: Path, name: str = "shop") -> Path:
    make_repo(folder, {"qa.toml": QA_TOML.format(name=name), "a.txt": "one\n"})
    return folder.resolve()


def _head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture
def paths(tmp_path: Path) -> QaPaths:
    return QaPaths(home=(tmp_path / "home").resolve()).ensure()


@pytest.fixture
def project(tmp_path: Path, paths: QaPaths) -> Path:
    folder = _project(tmp_path / "shop")
    register(paths, folder)
    return folder


class FakeRun:
    """Stands in for the pipeline. It keeps every call."""

    def __init__(self, exit_code: int = EXIT_OK, new: int = 0, message: str = "") -> None:
        self.calls: list[tuple[Path, str, str]] = []
        self.exit_code = exit_code
        self.new = new
        self.message = message
        self.error: Exception | None = None

    def __call__(self, project_dir: Path, paths: QaPaths, *, commit: str, trigger: str) -> PipelineResult:
        self.calls.append((project_dir, commit, trigger))
        if self.error is not None:
            raise self.error
        failed = self.exit_code == EXIT_FAILED
        return PipelineResult(
            status=RunStatus.FAILED if failed else RunStatus.FINISHED,
            exit_code=self.exit_code,
            run_id=None if failed else len(self.calls),
            counts=None if failed else RunCounts(findings_new=self.new),
            message=self.message,
        )


def _jobs(paths: QaPaths, status: JobStatus) -> list[Any]:
    with Store.open(paths.store) as store:
        return store.jobs_with_status(status)


def _actions(paths: QaPaths) -> list[str]:
    with Store.open(paths.store) as store:
        return [entry.action for entry in store.audit_entries()]


# ---- registered projects ---------------------------------------------------


def test_a_project_needs_a_config_and_a_repository(tmp_path: Path, paths: QaPaths) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(QueueError, match="Config file not found"):
        register(paths, plain)
    (plain / "qa.toml").write_text(QA_TOML.format(name="plain"), encoding="utf-8")
    with pytest.raises(QueueError, match="is not a git repository"):
        register(paths, plain)
    assert registered(paths) == []

    shop = _project(tmp_path / "shop")
    assert register(paths, shop) == shop and register(paths, shop) == shop  # twice is once
    other = _project(tmp_path / "other", "other")
    register(paths, other)
    assert registered(paths) == [shop, other] and runqueue.is_registered(paths, shop)
    assert unregister(paths, shop) and not unregister(paths, shop)
    assert registered(paths) == [other] and not runqueue.is_registered(paths, shop)


def test_a_broken_list_of_projects_is_an_error_not_an_empty_list(paths: QaPaths) -> None:
    for text in ("{not json", '{"projects": "no list"}', '{"projects": [1, 2]}', "[]"):
        runqueue.registry_file(paths).write_text(text, encoding="utf-8")
        with pytest.raises(QueueError, match="list of projects"):
            registered(paths)
        with pytest.raises(QueueError):
            work_once(paths, run=FakeRun())


# ---- notes -----------------------------------------------------------------


def test_a_note_has_exactly_the_known_form() -> None:
    good = f"qa-note 1\nproject=/code/shop\ncommit={SHA}\ntrigger=push\n"
    note = parse_note(good)
    assert isinstance(note, runqueue.Note) and (note.project, note.commit, note.trigger) == ("/code/shop", SHA, "push")
    assert isinstance(parse_note(good.replace("\n", "\r\n")), runqueue.Note)  # written on Windows
    bad = [
        "",
        good.replace("qa-note 1", "qa-note 2"),
        good + "command=rm -rf /\n",
        good + f"commit={SHA}\n",  # a key twice
        good.replace("trigger=push\n", ""),
        good.replace(SHA, "abc123"),
        good.replace(SHA, "HEAD"),
        good.replace("trigger=push", "trigger=nightly"),
        good.replace("project=/code/shop", "project="),
        good.replace("/code/shop", "/code/\x1b[2Jshop"),
        "just some text",
    ]
    for text in bad:
        answer = parse_note(text)
        assert isinstance(answer, str) and answer.endswith("."), text


def test_write_note_writes_what_the_hook_writes(tmp_path: Path) -> None:
    path = write_note(tmp_path / "queue", tmp_path / "shop", SHA)
    assert path.name.endswith(f"-{SHA}.note")
    assert path.read_text(encoding="utf-8") == f"qa-note 1\nproject={(tmp_path / 'shop').as_posix()}\ncommit={SHA}\ntrigger=push\n"
    assert list((tmp_path / "queue").glob("*.tmp")) == []
    with pytest.raises(QueueError, match="full commit ID"):
        write_note(tmp_path / "queue", tmp_path / "shop", "HEAD")


# ---- the worker ------------------------------------------------------------


def test_a_note_becomes_one_run(paths: QaPaths, project: Path) -> None:
    write_note(paths.queue, project, SHA)
    run = FakeRun(exit_code=EXIT_NEW_FINDINGS, new=2)
    seen: list[runqueue.JobResult] = []
    report = work_once(paths, run=run, after_run=seen.append)
    assert run.calls == [(project, SHA, "push")]
    assert report.notes_taken == 1 and not report.notes_refused and not report.busy
    (result,) = report.results
    assert (result.exit_code, result.run_id, result.new_findings, result.commit) == (EXIT_NEW_FINDINGS, 1, 2, SHA)
    assert seen == [result] and report.exit_code == EXIT_NEW_FINDINGS
    assert runqueue.waiting_notes(paths.queue) == []  # the note is gone
    (job,) = _jobs(paths, JobStatus.DONE)
    assert job.claimed_by == "qa-work" and job.error is None
    assert [action for action in _actions(paths) if action.startswith("queue.")] == ["queue.add", "queue.done"]
    text = runqueue.render_work(report)
    assert "Notes: 1 taken, 0 refused, 0 already in the queue.\n" in text
    assert f"done    shop commit {SHA[:10]} (push): run 1, 2 new item(s).\n" in text

    again = work_once(paths, run=run)
    assert again.results == [] and len(run.calls) == 1
    assert runqueue.render_work(again) == "The queue is empty. Nothing to do.\n"


def test_a_note_for_a_folder_that_is_not_registered_is_refused(tmp_path: Path, paths: QaPaths, project: Path) -> None:
    stranger = _project(tmp_path / "stranger", "stranger")
    note = write_note(paths.queue, stranger, SHA)
    (paths.queue / "garbage.note").write_text("run this: rm -rf /\n", encoding="utf-8")
    (paths.queue / "big.note").write_bytes(b"x" * 5000)
    (paths.queue / "not-a-note.txt").write_text("ignored\n", encoding="utf-8")
    run = FakeRun()
    report = work_once(paths, run=run)
    assert run.calls == [] and report.notes_taken == 0 and len(report.notes_refused) == 3
    refused = "\n".join(report.notes_refused)
    assert f"{note.name}: It names a folder that is not registered." in refused
    assert "garbage.note: It does not start with the line of a note." in refused
    assert "big.note: It is too big." in refused
    # A refused note is kept under another name, so it is not read again and you can look at it.
    names = sorted(item.name for item in paths.queue.iterdir())
    assert names == sorted(["big.note.rejected", "garbage.note.rejected", note.name + ".rejected", "not-a-note.txt"])
    assert _actions(paths).count("queue.refuse") == 3 and _jobs(paths, JobStatus.QUEUED) == []
    assert "  refused: garbage.note:" in runqueue.render_work(report)
    assert work_once(paths, run=run).notes_refused == []


def test_a_note_that_is_a_link_is_refused(tmp_path: Path, paths: QaPaths, project: Path) -> None:
    real = write_note(tmp_path / "elsewhere", project, SHA)
    (paths.queue / "link.note").symlink_to(real)
    run = FakeRun()
    report = work_once(paths, run=run)
    assert run.calls == [] and report.notes_refused == ["link.note: It is not a normal file."]


def test_the_same_run_is_queued_only_once(paths: QaPaths, project: Path) -> None:
    write_note(paths.queue, project, SHA)
    write_note(paths.queue, project, SHA)
    write_note(paths.queue, project, "b" * 40)
    run = FakeRun()
    report = work_once(paths, run=run)
    assert (report.notes_taken, report.duplicates) == (2, 1)
    assert sorted(commit for _folder, commit, _trigger in run.calls) == [SHA, "b" * 40]


def test_nightly_queues_the_newest_commit_of_every_registered_project(tmp_path: Path, paths: QaPaths, project: Path) -> None:
    other = _project(tmp_path / "other", "other")
    register(paths, other)
    gone = _project(tmp_path / "gone", "gone")
    register(paths, gone)
    (gone / ".git").rename(tmp_path / "moved-git")  # the repository is not there any more
    run = FakeRun()
    report = work_once(paths, nightly=True, run=run)
    assert run.calls == [(project, _head(project), "nightly"), (other, _head(other), "nightly")]
    assert report.nightly_added == 2 and len(report.problems) == 1 and "No nightly run for it." in report.problems[0]
    assert "Nightly: 2 run(s) were put into the queue.\n" in runqueue.render_work(report)
    # Without --nightly nothing is queued by itself.
    assert work_once(paths, run=run).results == []


def test_a_failed_run_does_not_stop_the_other_jobs(paths: QaPaths, project: Path) -> None:
    write_note(paths.queue, project, SHA)
    write_note(paths.queue, project, "b" * 40)

    class FailFirst(FakeRun):
        def __call__(self, project_dir: Path, paths: QaPaths, *, commit: str, trigger: str) -> PipelineResult:
            self.error = RuntimeError("the password is hunter2") if commit == SHA else None
            return super().__call__(project_dir, paths, commit=commit, trigger=trigger)

    run = FailFirst()
    report = work_once(paths, run=run)
    first = next(result for result in report.results if result.commit == SHA)
    second = next(result for result in report.results if result.commit != SHA)
    assert first.exit_code == EXIT_FAILED and first.message == "The run failed with an unexpected error (RuntimeError)."
    assert second.exit_code == EXIT_OK and report.exit_code == EXIT_FAILED and len(run.calls) == 2
    (failed,) = _jobs(paths, JobStatus.FAILED)
    assert failed.error == first.message and "hunter2" not in runqueue.render_work(report)
    assert len(_jobs(paths, JobStatus.DONE)) == 1

    write_note(paths.queue, project, "c" * 40)
    stopped = work_once(paths, run=FakeRun(exit_code=EXIT_FAILED, message="The sandbox is not available."))
    assert stopped.results[0].message == "The sandbox is not available."
    assert f"FAILED  shop commit {'c' * 10} (push): The sandbox is not available.\n" in runqueue.render_work(stopped)


def test_a_job_of_a_worker_that_died_is_marked_as_failed_and_not_started_again(paths: QaPaths, project: Path) -> None:
    with Store.open(paths.store) as store:
        job_id = store.enqueue_job("run", {"project_dir": str(project), "commit": SHA, "trigger": "push"})
        assert store.claim_job("qa-work", Profile.NONE) is not None  # ... and then the worker died
    run = FakeRun()
    report = work_once(paths, run=run)
    assert report.died == 1 and run.calls == []
    (failed,) = _jobs(paths, JobStatus.FAILED)
    assert failed.id == job_id and failed.error == runqueue.DIED
    assert "1 job(s) of a worker that stopped were marked as failed.\n" in runqueue.render_work(report)


def test_a_job_that_this_machine_cannot_run_stays_in_the_queue(paths: QaPaths, project: Path) -> None:
    with Store.open(paths.store) as store:
        store.enqueue_job("run", {"project_dir": str(project), "commit": SHA, "trigger": "push"}, JobNeeds(profile=Profile.GPU_24))
    run = FakeRun()
    report = work_once(paths, profile=Profile.NONE, run=run)
    assert run.calls == [] and len(report.waiting) == 1 and "gpu-24" in report.waiting[0]
    assert len(_jobs(paths, JobStatus.QUEUED)) == 1 and "waiting job " in runqueue.render_work(report)
    assert work_once(paths, profile=Profile.GPU_24, run=run).results[0].exit_code == EXIT_OK


def test_a_job_for_a_project_that_was_taken_off_the_list_is_not_run(paths: QaPaths, project: Path) -> None:
    with Store.open(paths.store) as store:
        store.enqueue_job("run", {"project_dir": str(project), "commit": SHA, "trigger": "push"})
        store.enqueue_job("run", {"project_dir": str(project), "commit": "HEAD; rm -rf /", "trigger": "push"})
        store.enqueue_job("format-disk", {"project_dir": str(project), "commit": SHA, "trigger": "push"})
    unregister(paths, project)
    run = FakeRun()
    report = work_once(paths, run=run)
    assert run.calls == [] and [result.exit_code for result in report.results] == [EXIT_FAILED] * 3
    assert all("was not run" in result.message for result in report.results)
    register(paths, project)
    write_note(paths.queue, project, SHA)
    assert len(work_once(paths, run=run).results) == 1 and run.calls == [(project, SHA, "push")]


def test_only_one_worker_at_a_time(paths: QaPaths, project: Path) -> None:
    write_note(paths.queue, project, SHA)
    run = FakeRun()
    with runqueue.single_instance(paths.home / runqueue.LOCK_NAME) as free:
        assert free
        report = work_once(paths, run=run)
        assert report.busy and run.calls == [] and len(runqueue.waiting_notes(paths.queue)) == 1
        assert runqueue.render_work(report) == 'Another "qa work" is running. Nothing was done.\n'
    assert not work_once(paths, run=run).busy and len(run.calls) == 1  # the lock is free again


def test_the_store_is_closed_while_a_run_works(paths: QaPaths, project: Path) -> None:
    """The pipeline opens the store itself. A second open connection must not block it."""
    write_note(paths.queue, project, SHA)

    def run(project_dir: Path, run_paths: QaPaths, *, commit: str, trigger: str) -> PipelineResult:
        with Store.open(run_paths.store) as store:  # a write, like the real pipeline does
            store.audit("qa", "run.start", {"commit": commit})
        return PipelineResult(status=RunStatus.FINISHED, exit_code=EXIT_OK, run_id=7, counts=RunCounts())

    report = work_once(paths, run=run)
    assert report.results[0].run_id == 7 and "run.start" in _actions(paths)
    assert os.path.exists(paths.home / runqueue.LOCK_NAME)
