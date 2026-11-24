"""The background worker of the AI QA engineer: one job at a time.

A job is "prepare" (explore the app, then write the test cases) or "run" (run the
cases). Only one browser and one model call are busy at a time, so a small server
(for example a VPS with 12 GB that also runs other things) is not filled up.
"""

from __future__ import annotations

import queue
import threading
import traceback
from collections.abc import Callable
from pathlib import Path

from qa import devtools
from qa.studio import plan
from qa.studio.browse import Browse
from qa.studio.db import Case, Project, Studio
from qa.studio.explore import explore
from qa.studio.run import Runner

Planner = Callable[[Studio, Project, list[dict]], int]  # adds the model's cases, returns how many


class Worker:
    def __init__(self, studio: Studio, folder: Path, *, ai_planner: Planner | None = None,
                 browse_factory: Callable[[str], Browse] | None = None) -> None:
        self.studio = studio
        self.shots = folder / "shots"
        self.ai_planner = ai_planner
        self._factory = browse_factory or (lambda url: Browse(url))
        self._jobs: queue.Queue[tuple[str, int]] = queue.Queue()
        self._stop: set[int] = set()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.busy = ""

    def start(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self.studio.end_unfinished()
                self._thread = threading.Thread(target=self._loop, name="studio-worker", daemon=True)
                self._thread.start()

    def prepare(self, project_id: int) -> None:
        self.studio.set_project_state(project_id, "exploring", "Waiting for the worker.")
        self._jobs.put(("prepare", project_id))
        self.start()

    def run(self, project_id: int, devices: list[str]) -> int:
        run = self.studio.add_run(project_id, devices)
        self._jobs.put(("run", run.id))
        self.start()
        return run.id

    def stop(self, run_id: int) -> None:
        self._stop.add(run_id)

    def waiting(self) -> int:
        return self._jobs.qsize()

    def _loop(self) -> None:
        while True:
            kind, item = self._jobs.get()
            self.busy = f"{kind} {item}"
            try:
                if kind == "prepare":
                    self._prepare(item)
                elif kind == "run":
                    if item in self._stop:
                        self.studio.set_run_state(item, "stopped", "Stopped before it started.")
                    else:
                        Runner(self.studio, self.shots, should_stop=lambda run_id: run_id in self._stop,
                               browse_factory=self._factory).run(item)
            except Exception as err:  # noqa: BLE001 - one broken job must not stop the worker
                self._failed(kind, item, err)
            finally:
                self.busy = ""
                self._jobs.task_done()

    def _failed(self, kind: str, item: int, err: Exception) -> None:
        text = str(err) or type(err).__name__
        traceback.print_exc()
        if kind == "prepare":
            self.studio.set_project_state(item, "failed", text)
            self.studio.say(item, "fail", f"Preparing stopped: {text}")
        else:
            self.studio.set_run_state(item, "failed", text)
            run = self.studio.run(item)
            self.studio.say(run.project_id, "fail", f"The run stopped: {text}", item)

    def _prepare(self, project_id: int) -> None:
        studio = self.studio
        project = studio.project(project_id)

        def say(text: str) -> None:
            studio.say(project_id, "explore", text)

        studio.set_project_state(project_id, "exploring", "Reading the pages of the app.")
        say(f"Opening {project.url} in a fresh browser.")
        try:
            with self._factory(project.url) as browse:
                pages = explore(browse, project.url, say=say)
        except devtools.BrowserError as err:
            studio.set_project_state(project_id, "failed", str(err))
            say(f"The browser could not be used: {err}")
            return
        if not pages:
            studio.set_project_state(project_id, "failed", "No page of the app could be opened.")
            say("No page could be opened. Check the address, and that the app is running.")
            return
        studio.clear_pages(project_id)
        for page in pages:
            studio.save_page(project_id, str(page["url"]), str(page.get("title") or ""), page)
        studio.set_project_state(project_id, "planning", "Writing the test cases.")
        login = (project.login_user, project.login_secret) if project.login_user else None
        drafts = plan.rule_cases(pages, login)
        kept: set[int] = set()
        new = 0
        for draft in drafts:
            case, fresh = save_draft(studio, project_id, draft)
            kept.add(case.id)
            new += fresh
        retired = studio.retire_cases(project_id, "rule", kept)
        studio.say(project_id, "plan", f"Wrote {len(drafts)} test cases from the fixed QA rules"
                   + (f" ({new} new)" if new != len(drafts) else "")
                   + (f"; {retired} are no longer in the app and were retired." if retired else "."))
        if self.ai_planner is not None:
            try:
                added = self.ai_planner(studio, project, pages)
                studio.say(project_id, "plan", f"The model added {added} test cases from your description." if added
                           else "The model added no test cases.")
            except Exception as err:  # noqa: BLE001 - the rule cases are still there
                studio.say(project_id, "fail", f"The model could not add cases: {err}")
        studio.set_project_state(project_id, "ready", "")
        studio.say(project_id, "ready", "The test plan is ready. Check the cases, then start a run.")


def save_draft(studio: Studio, project_id: int, draft: plan.Draft) -> tuple[Case, bool]:
    return studio.save_case(project_id, source=draft.source, feature=draft.feature, title=draft.title, kind=draft.kind,
                            priority=draft.priority, page_url=draft.page_url, steps=draft.steps, checks=draft.checks,
                            expected=draft.expected, test_data=draft.test_data, changes_data=draft.changes_data)


def add_draft(studio: Studio, project_id: int, draft: plan.Draft) -> None:
    studio.add_case(project_id, feature=draft.feature, title=draft.title, kind=draft.kind, priority=draft.priority,
                    page_url=draft.page_url, steps=draft.steps, checks=draft.checks, expected=draft.expected,
                    test_data=draft.test_data, changes_data=draft.changes_data, source=draft.source)
