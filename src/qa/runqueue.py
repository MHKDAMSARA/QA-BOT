from __future__ import annotations

import json
import os
import re
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from qa.checkout import git_read, is_commit_id
from qa.config import ConfigError, load_config
from qa.models import Job, JobStatus, Profile, WaitingJob
from qa.paths import QaPaths
from qa.pipeline import EXIT_FAILED, EXIT_OK, PipelineResult, run_pipeline
from qa.safe_text import one_line
from qa.store import Store
from qa.textfiles import load_json

NOTE_HEAD = 'qa-note 1'
NOTE_SUFFIX = '.note'
REJECTED_SUFFIX = '.rejected'
MAX_NOTE_BYTES = 4096
MAX_NOTES_PER_PASS = 200
JOB_KIND = 'run'
ACTOR = 'qa'
WORKER = 'qa-work'
REGISTRY_NAME = 'projects.json'
LOCK_NAME = 'work.lock'
STOP_NAME = 'STOP'
STOPPED = (
    'Stopped by you: the stop switch is on. Turn it off with "qa resume", or on the Status page of the hub.'
)
PUSH = 'push'
NIGHTLY = 'nightly'
DIED = 'The worker stopped before this run ended. It is not started again by itself.'

_NOTE_KEYS = ('project', 'commit', 'trigger')
_NOTE_NAME = re.compile(r'[A-Za-z0-9._-]{1,200}')

Runner = Callable[..., PipelineResult]


class QueueError(Exception):
    pass


def _same(path: Path) -> str:
    return os.path.normcase(str(path))


def registry_file(paths: QaPaths) -> Path:
    return paths.home / REGISTRY_NAME


def registered(paths: QaPaths) -> list[Path]:
    path = registry_file(paths)
    try:
        data = load_json(path)
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        raise QueueError(f'The list of projects cannot be read: {path}') from None
    projects = data.get('projects') if isinstance(data, dict) else None
    if not isinstance(projects, list) or not all(isinstance(item, str) and item for item in projects):
        raise QueueError(f'The list of projects is not valid: {path}')
    return [Path(item) for item in projects]


def _save(paths: QaPaths, projects: list[Path]) -> None:
    path = registry_file(paths)
    text = json.dumps({'version': 1, 'projects': [str(item) for item in projects]}, indent=2) + '\n'
    temp = path.with_name(path.name + '.tmp')
    try:
        paths.ensure()
        temp.write_text(text, encoding='utf-8')
        os.replace(temp, path)
    except OSError:
        raise QueueError(f'The list of projects cannot be written: {path}') from None


def register(paths: QaPaths, project_dir: Path) -> Path:
    folder = project_dir.resolve()
    try:
        load_config(folder)
    except ConfigError as err:
        raise QueueError(str(err)) from None
    if git_read(folder, ['rev-parse', '--git-dir']) is None:
        raise QueueError(f'This folder is not a git repository: {folder}')
    projects = registered(paths)
    if _same(folder) not in {_same(item) for item in projects}:
        _save(paths, [*projects, folder])
    return folder


def unregister(paths: QaPaths, project_dir: Path) -> bool:
    folder = project_dir.resolve()
    projects = registered(paths)
    left = [item for item in projects if _same(item) != _same(folder)]
    if len(left) == len(projects):
        return False
    _save(paths, left)
    return True


def _registered_folder(paths: QaPaths, text: str) -> Path | None:
    try:
        wanted = _same(Path(text).resolve())
    except (OSError, ValueError):
        return None
    return next((item for item in registered(paths) if _same(item) == wanted), None)


def is_registered(paths: QaPaths, project_dir: Path) -> bool:
    return _registered_folder(paths, str(project_dir)) is not None


def stop_file(paths: QaPaths) -> Path:
    return paths.home / STOP_NAME


def is_stopped(paths: QaPaths) -> bool:
    return stop_file(paths).exists()


def set_stopped(paths: QaPaths, stopped: bool) -> None:
    path = stop_file(paths)
    try:
        if stopped:
            paths.ensure()
            path.write_text('The worker starts no run while this file is here.\n', encoding='utf-8')
        else:
            path.unlink(missing_ok=True)
    except OSError:
        raise QueueError(f'The stop switch cannot be changed: {path}') from None


class Note(BaseModel):
    project: str
    commit: str
    trigger: str = PUSH


def note_text(project_dir: Path, commit: str, trigger: str = PUSH) -> str:
    return f'{NOTE_HEAD}\nproject={project_dir.as_posix()}\ncommit={commit}\ntrigger={trigger}\n'


def write_note(queue_dir: Path, project_dir: Path, commit: str, trigger: str = PUSH) -> Path:
    if not is_commit_id(commit):
        raise QueueError('A note needs a full commit ID.')
    name = f'{datetime.now(UTC):%Y%m%dT%H%M%S.%f}-{secrets.token_hex(4)}-{commit}'
    path = queue_dir / (name + NOTE_SUFFIX)
    temp = queue_dir / (name + '.tmp')
    try:
        queue_dir.mkdir(parents=True, exist_ok=True)
        temp.write_text(note_text(project_dir, commit, trigger), encoding='utf-8', newline='\n')
        os.replace(temp, path)
    except OSError:
        raise QueueError(f'The note cannot be written into {queue_dir}') from None
    return path


def parse_note(text: str) -> Note | str:
    lines = text.replace('\r\n', '\n').split('\n')
    if lines and lines[-1] == '':
        lines.pop()
    if not lines or lines[0] != NOTE_HEAD:
        return 'It does not start with the line of a note.'
    values: dict[str, str] = {}
    for line in lines[1:]:
        key, mark, value = line.partition('=')
        if not mark or key not in _NOTE_KEYS or key in values:
            return 'It has a line that a note must not have.'
        values[key] = value
    if set(values) != set(_NOTE_KEYS):
        return 'A line is missing.'
    if not is_commit_id(values['commit']):
        return 'It has no full commit ID.'
    if values['trigger'] != PUSH:
        return 'It has a trigger that a note must not have.'
    if not values['project'] or any(ord(ch) < 32 for ch in values['project']):
        return 'It names no project folder.'
    return Note(**values)


def _read_note(path: Path) -> Note | str:
    try:
        if path.is_symlink() or not path.is_file():
            return 'It is not a normal file.'
        if path.stat().st_size > MAX_NOTE_BYTES:
            return 'It is too big.'
        return parse_note(path.read_bytes().decode('utf-8'))
    except UnicodeDecodeError:
        return 'It is not UTF-8 text.'
    except OSError:
        return 'It cannot be read.'


def waiting_notes(queue_dir: Path) -> list[Path]:
    try:
        found = [item for item in queue_dir.iterdir() if item.name.endswith(NOTE_SUFFIX)]
    except OSError:
        return []
    return sorted(found, key=lambda item: item.name)


@contextmanager
def single_instance(path: Path) -> Iterator[bool]:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open('a+b')
    try:
        try:
            if os.name == 'nt':
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            try:
                if os.name == 'nt':
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        handle.close()


class JobResult(BaseModel):
    job_id: int
    project: str
    commit: str
    trigger: str
    exit_code: int
    run_id: int | None = None
    new_findings: int | None = None
    message: str = ''


class WorkReport(BaseModel):
    busy: bool = False
    stopped: bool = False
    notes_taken: int = 0
    notes_refused: list[str] = Field(default_factory=list)
    duplicates: int = 0
    nightly_added: int = 0
    problems: list[str] = Field(default_factory=list)
    died: int = 0
    results: list[JobResult] = Field(default_factory=list)
    waiting: list[str] = Field(default_factory=list)

    @property
    def exit_code(self) -> int:
        codes = [result.exit_code for result in self.results]
        return max(codes, default=EXIT_OK)


def job_facts(job: Job) -> tuple[str, str, str]:
    data = job.payload
    return str(data.get('project_dir', '')), str(data.get('commit', '')), str(data.get('trigger', ''))


def _is_queued(store: Store, project: Path, commit: str, trigger: str) -> bool:
    for job in store.jobs_with_status(JobStatus.QUEUED):
        folder, sha, kind = job_facts(job)
        if (
            job.kind == JOB_KIND
            and _same(Path(folder)) == _same(project)
            and sha == commit
            and kind == trigger
        ):
            return True
    return False


def _add_job(store: Store, project: Path, commit: str, trigger: str) -> bool:
    if _is_queued(store, project, commit, trigger):
        return False
    job_id = store.enqueue_job(JOB_KIND, {'project_dir': str(project), 'commit': commit, 'trigger': trigger})
    store.audit(
        ACTOR, 'queue.add', {'job': job_id, 'project': str(project), 'commit': commit, 'trigger': trigger}
    )
    return True


def add_run(paths: QaPaths, project_dir: Path, commit: str, trigger: str = 'manual') -> bool:
    project = _registered_folder(paths, str(project_dir))
    if project is None:
        raise QueueError('This project is not registered. Use "qa project add" first.')
    if not is_commit_id(commit):
        raise QueueError('A run needs a full commit ID.')
    paths.ensure()
    with Store.open(paths.store) as store:
        return _add_job(store, project, commit, trigger)


def _refuse(store: Store, path: Path, reason: str, report: WorkReport) -> None:
    name = path.name if _NOTE_NAME.fullmatch(path.name) else '(a file with an unusual name)'
    report.notes_refused.append(f'{name}: {reason}')
    store.audit(ACTOR, 'queue.refuse', {'note': name, 'reason': reason})
    try:
        os.replace(path, path.with_name(path.name + REJECTED_SUFFIX))
    except OSError:
        report.problems.append(f'The refused note {name} could not be renamed.')


def _take_notes(store: Store, paths: QaPaths, report: WorkReport) -> None:
    for path in waiting_notes(paths.queue)[:MAX_NOTES_PER_PASS]:
        note = _read_note(path)
        if isinstance(note, str):
            _refuse(store, path, note, report)
            continue
        project = _registered_folder(paths, note.project)
        if project is None:
            _refuse(store, path, 'It names a folder that is not registered. Use "qa project add".', report)
            continue
        if _add_job(store, project, note.commit, note.trigger):
            report.notes_taken += 1
        else:
            report.duplicates += 1
        try:
            path.unlink()
        except OSError:
            report.problems.append(f'The note {path.name} could not be removed.')


def _add_nightly(store: Store, paths: QaPaths, report: WorkReport) -> None:
    for project in registered(paths):
        sha = (git_read(project, ['rev-parse', '--verify', '--quiet', 'HEAD^{commit}']) or '').strip()
        if not is_commit_id(sha):
            report.problems.append(
                f'The newest commit of {project} could not be read. No nightly run for it.'
            )
            continue
        if _add_job(store, project, sha, NIGHTLY):
            report.nightly_added += 1
        else:
            report.duplicates += 1


def _fail_dead_jobs(store: Store, report: WorkReport) -> None:
    for job in store.jobs_with_status(JobStatus.CLAIMED):
        store.complete_job(job.id, error=DIED)
        store.audit(ACTOR, 'queue.died', {'job': job.id})
        report.died += 1


def _run_job(job: Job, paths: QaPaths, run: Runner) -> tuple[JobResult, str | None]:
    folder, commit, trigger = job_facts(job)
    result = JobResult(job_id=job.id, project=folder, commit=commit, trigger=trigger, exit_code=EXIT_FAILED)
    project = _registered_folder(paths, folder) if folder else None
    if job.kind != JOB_KIND or project is None or not is_commit_id(commit):
        result.message = 'This job names no registered project or no full commit ID. It was not run.'
        return result, result.message
    try:
        done = run(project, paths, commit=commit, trigger=trigger)
    except Exception as exc:
        result.message = f'The run failed with an unexpected error ({type(exc).__name__}).'
        return result, result.message
    result.exit_code = done.exit_code
    result.run_id = done.run_id
    result.new_findings = done.counts.findings_new if done.counts is not None else None
    result.message = one_line(done.message, 300)
    return result, (result.message or 'The run failed.') if done.exit_code == EXIT_FAILED else None


def work_once(
    paths: QaPaths,
    *,
    nightly: bool = False,
    profile: Profile = Profile.NONE,
    capabilities: tuple[str, ...] = (),
    run: Runner = run_pipeline,
    after_run: Callable[[JobResult], Any] | None = None,
) -> WorkReport:
    report = WorkReport()
    paths.ensure()
    with single_instance(paths.home / LOCK_NAME) as free:
        if not free:
            report.busy = True
            return report
        registered(paths)
        if is_stopped(paths):
            report.stopped = True
            return report
        with Store.open(paths.store) as store:
            _fail_dead_jobs(store, report)
            _take_notes(store, paths, report)
            if nightly:
                _add_nightly(store, paths, report)
        while True:
            if is_stopped(paths):
                report.stopped = True
                break
            with Store.open(paths.store) as store:
                job = store.claim_job(WORKER, profile, capabilities)
                if job is None:
                    waiting: list[WaitingJob] = store.waiting_jobs(profile, capabilities)
                    report.waiting = [f'job {item.job.id}: {one_line(item.reason, 200)}' for item in waiting]
                    break
            result, error = _run_job(job, paths, run)
            with Store.open(paths.store) as store:
                store.complete_job(job.id, error=error)
                store.audit(
                    ACTOR,
                    'queue.done',
                    {
                        'job': job.id,
                        'run_id': result.run_id,
                        'exit_code': result.exit_code,
                        'trigger': result.trigger,
                    },
                )
            report.results.append(result)
            if after_run is not None:
                after_run(result)
    return report


def render_work(report: WorkReport) -> str:
    if report.busy:
        return 'Another "qa work" is running. Nothing was done.\n'
    lines: list[str] = []
    if report.died:
        lines.append(f'{report.died} job(s) of a worker that stopped were marked as failed.')
    if report.notes_taken or report.notes_refused or report.duplicates:
        lines.append(
            f'Notes: {report.notes_taken} taken, {len(report.notes_refused)} refused, '
            f'{report.duplicates} already in the queue.'
        )
    lines += [f'  refused: {one_line(text, 300)}' for text in report.notes_refused]
    if report.nightly_added:
        lines.append(f'Nightly: {report.nightly_added} run(s) were put into the queue.')
    for result in report.results:
        name = one_line(Path(result.project).name or result.project, 80)
        what = f'{name} commit {result.commit[:10]} ({one_line(result.trigger, 20)})'
        if result.exit_code == EXIT_FAILED:
            lines.append(f'FAILED  {what}: {result.message or "the run failed."}')
        else:
            new = result.new_findings if result.new_findings is not None else 0
            lines.append(f'done    {what}: run {result.run_id}, {new} new item(s).')
    lines += [f'waiting {text}' for text in report.waiting]
    lines += [f'Problem: {one_line(text, 300)}' for text in report.problems]
    if report.stopped:
        lines.append(STOPPED)
    if not lines:
        lines.append('The queue is empty. Nothing to do.')
    return '\n'.join(lines) + '\n'
