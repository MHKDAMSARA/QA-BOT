"""Runs that start by themselves: every project can have a time, every day or on the working days.

The hub looks at the clock twice a minute. A run that was missed, because the computer was off or asleep, starts as soon
as the hub works again on the same day. A run never starts while the app is being read or while a run of the same project
is not finished: that day is left out, and the project says so.
"""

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

DAYS = {"": "Off", "all": "Every day", "week": "Monday to Friday"}
EVERY_S = 30.0
_TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")


def valid_time(text: str) -> bool:
    return bool(_TIME.fullmatch(text))


def _on(project: Project, day: datetime) -> bool:
    return project.run_days == "all" or (project.run_days == "week" and day.weekday() < 5)


def due(project: Project, moment: datetime) -> bool:
    """Is it time for the run of this day, and did it not start yet?"""
    return (valid_time(project.run_at) and _on(project, moment) and project.last_auto < f"{moment:%Y-%m-%d}"
            and f"{moment:%H:%M}" >= project.run_at)


def next_run(project: Project, moment: datetime) -> datetime | None:
    """When the next run starts by itself (local time)."""
    if not valid_time(project.run_at) or project.run_days not in ("all", "week"):
        return None
    hour, minute = map(int, project.run_at.split(":"))
    for ahead in range(8):
        day = (moment + timedelta(days=ahead)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if _on(project, day) and project.last_auto < f"{day:%Y-%m-%d}":
            return max(day, moment)
    return None


def first_day(run_at: str, moment: datetime) -> str:
    """The ``last_auto`` of a schedule that is made now: a time that is over today counts from the next day."""
    return f"{moment:%Y-%m-%d}" if f"{moment:%H:%M}" >= run_at else ""


class Scheduler:
    def __init__(self, worker: Worker, *, clock: Callable[[], datetime] = datetime.now) -> None:
        self.worker = worker
        self._clock = clock
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="studio-schedule", daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        wait = threading.Event()
        while True:
            try:
                self.tick()
            except Exception as err:  # noqa: BLE001 - one bad moment (a locked file) must not end the schedule
                print(f"The schedule could not look at the projects: {err}", file=sys.stderr)
            wait.wait(EVERY_S)

    def tick(self) -> list[int]:
        """Start what is due. Returns the runs that were started."""
        studio, moment, started = self.worker.studio, self._clock(), []
        for project in studio.projects():
            if not due(project, moment):
                continue
            studio.update_project(project.id, last_auto=f"{moment:%Y-%m-%d}")
            why = ""
            if project.state in ("exploring", "planning"):
                why = "the app is being read"
            elif any(run.state in ("queued", "running") for run in studio.runs(project.id, limit=5)):
                why = "a run is not finished yet"
            elif not studio.cases(project.id, enabled_only=True):
                why = "there is no test case to run"
            if why:
                studio.say(project.id, "stop", f"The run of {project.run_at} was left out today: {why}.")
            else:
                started.append(self.worker.run(project.id, project.devices, auto=True))
        return started


@contextmanager
def awake() -> Iterator[None]:
    """Windows does not go to sleep by itself while this thread works (closing the lid still does it)."""
    kernel = getattr(getattr(ctypes, "windll", None), "kernel32", None)
    if kernel is None:
        yield
        return
    kernel.SetThreadExecutionState(ctypes.c_uint32(0x80000001))  # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
    try:
        yield
    finally:
        kernel.SetThreadExecutionState(ctypes.c_uint32(0x80000000))
