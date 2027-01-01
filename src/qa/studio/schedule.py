from __future__ import annotations

import ctypes
import re
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from qa.studio.db import Project

if TYPE_CHECKING:
    from qa.studio.worker import Worker

DAYS = {'': 'Off', 'all': 'Every day', 'week': 'Monday to Friday'}
EVERY_S = 30.0
_TIME = re.compile(r'(?:[01]\d|2[0-3]):[0-5]\d')


def valid_time(text: str) -> bool:
    return bool(_TIME.fullmatch(text))


def _on(project: Project, day: datetime) -> bool:
    return project.run_days == 'all' or (project.run_days == 'week' and day.weekday() < 5)


def due(project: Project, moment: datetime) -> bool:
    return (
        valid_time(project.run_at)
        and _on(project, moment)
        and project.last_auto < f'{moment:%Y-%m-%d}'
        and f'{moment:%H:%M}' >= project.run_at
    )


def next_run(project: Project, moment: datetime) -> datetime | None:
    if not valid_time(project.run_at) or project.run_days not in ('all', 'week'):
        return None
    hour, minute = map(int, project.run_at.split(':'))
    for ahead in range(8):
        day = (moment + timedelta(days=ahead)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if _on(project, day) and project.last_auto < f'{day:%Y-%m-%d}':
            return max(day, moment)
    return None


def first_day(run_at: str, moment: datetime) -> str:
    return f'{moment:%Y-%m-%d}' if f'{moment:%H:%M}' >= run_at else ''


class Scheduler:
    def __init__(self, worker: Worker, *, clock: Callable[[], datetime] = datetime.now) -> None:
        self.worker = worker
        self._clock = clock
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name='studio-schedule', daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        wait = threading.Event()
        while True:
            try:
                self.tick()
            except Exception as err:
                print(f'The schedule could not look at the projects: {err}', file=sys.stderr)
            wait.wait(EVERY_S)

    def tick(self) -> list[int]:
        studio, moment, started = self.worker.studio, self._clock(), []
        for project in studio.projects():
            if not due(project, moment):
                continue
            studio.update_project(project.id, last_auto=f'{moment:%Y-%m-%d}')
            why = ''
            if project.state in ('exploring', 'planning'):
                why = 'the app is being read'
            elif any(run.state in ('queued', 'running') for run in studio.runs(project.id, limit=5)):
                why = 'a run is not finished yet'
            elif not studio.cases(project.id, enabled_only=True):
                why = 'there is no test case to run'
            if why:
                studio.say(project.id, 'stop', f'The run of {project.run_at} was left out today: {why}.')
            else:
                started.append(self.worker.run(project.id, project.devices, auto=True))
        return started


@contextmanager
def awake() -> Iterator[None]:
    kernel = getattr(getattr(ctypes, 'windll', None), 'kernel32', None)
    if kernel is None:
        yield
        return
    kernel.SetThreadExecutionState(ctypes.c_uint32(0x80000001))
    try:
        yield
    finally:
        kernel.SetThreadExecutionState(ctypes.c_uint32(0x80000000))
