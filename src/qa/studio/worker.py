"""The background worker of the AI QA engineer: one job at a time.

A job is "prepare" (read the app, then write the test cases) or "run" (run the
cases). Only one browser, one test machine and one model call are busy at a time, so
a small server (for example a VPS with 12 GB that also runs other things) is not
filled up. Web apps are read and run in the browser; desktop apps in the test
machines of the lab (Docker).
"""

from __future__ import annotations

import queue
import threading
import traceback
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

from qa import devtools
from qa.lab.docker import LabError
from qa.lab.machines import Lab
from qa.lab.screen import Machine
from qa.studio import plan
from qa.studio.browse import Browse
from qa.studio.db import Case, Project, Seen, Studio
from qa.studio import access, android, inside, message
from qa.studio.desktop import DesktopRunner, app_file, read_app, template_of
from qa.studio.explore import MAX_PAGES, explore
from qa.studio.live import LiveScreen
from qa.studio.run import Runner
from qa.studio.schedule import awake

Planner = Callable[[Studio, Project, list[dict]], int]  # adds the model's cases, returns how many


class Worker:
    def __init__(self, studio: Studio, folder: Path, *, ai_planner: Planner | None = None,
                 browse_factory: Callable[[str], Browse] | None = None, lab: Lab | None = None,
                 machine_factory: Callable[[Project], AbstractContextManager[Machine]] | None = None,
                 android_lab: android.AndroidLab | None = None) -> None:
        self.studio = studio
        self.folder = folder
        self.shots = folder / "shots"
        self.ai_planner = ai_planner
        self.lab = lab
        self.live = LiveScreen()  # what a working run shows on its live page
        self.android = android_lab or android.AndroidLab()
        self.notes: list[str] = []  # what the jobs without a project did (the uninstall of a deleted project)
        self._forget: dict[int, dict] = {}
        self._factory = browse_factory or (lambda url: Browse(url))
        self._machine_factory = machine_factory
        self._jobs: queue.Queue[tuple[str, int]] = queue.Queue()
        self._stop: set[int] = set()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.busy = ""
        self.link = ""  # the address of the hub, for the messages about runs

    def start(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                # Not end_unfinished() here: the job that starts this thread is already queued.
                # The hub marks the runs of an earlier process as stopped when it starts.
                self._thread = threading.Thread(target=self._loop, name="studio-worker", daemon=True)
                self._thread.start()

    def prepare(self, project_id: int) -> None:
        self.studio.set_project_state(project_id, "exploring", "Waiting for the worker.")
        self._jobs.put(("prepare", project_id))
        self.start()

    def run(self, project_id: int, devices: list[str], picks: list[tuple[int, str]] | None = None, *, auto: bool = False) -> int:
        run = self.studio.add_run(project_id, devices, picks, auto=auto)
        self._jobs.put(("run", run.id))
        self.start()
        return run.id

    def forget_android(self, config: dict) -> None:
        """Remove the app of a deleted project from the phones where QA Bot installed it, as a job:
        it waits for the job that uses the phone now."""
        with self._lock:
            key = max(self._forget, default=0) + 1
            self._forget[key] = config
        self._jobs.put(("uninstall", key))
        self.start()

    def stop(self, run_id: int) -> None:
        self._stop.add(run_id)

    def waiting(self) -> int:
        return self._jobs.qsize()

    def _loop(self) -> None:
        while True:
            kind, item = self._jobs.get()
            self.busy = f"{kind} {item}"
            try:
                with awake():
                    self._do(kind, item)
            except Exception as err:  # noqa: BLE001 - one broken job must not stop the worker
                self._failed(kind, item, err)
            finally:
                self.busy = ""
                if kind == "run":
                    self._tell(item)
                self._jobs.task_done()

    def _tell(self, run_id: int) -> None:
        try:
            message.after_run(self.studio, run_id, self.link)
        except Exception:  # noqa: BLE001 - a message that is not sent must not stop the worker
            traceback.print_exc()

    def _do(self, kind: str, item: int) -> None:
        if kind == "prepare":
            self._prepare(item)
        elif kind == "uninstall":
            with self._lock:
                config = self._forget.pop(item, {})
            self.notes = (self.notes + android.uninstall_ours(self.android, config))[-20:]
        elif kind == "run":
            if item in self._stop:
                self.studio.set_run_state(item, "stopped", "Stopped before it started.")
            elif self.studio.project(self.studio.run(item).project_id).kind == "android":
                android.AndroidRunner(self.studio, self.shots, lab=self.android, folder=self.folder, live=self.live,
                                      should_stop=lambda run_id: run_id in self._stop).run(item)
            elif self.studio.project(self.studio.run(item).project_id).kind != "web":
                DesktopRunner(self.studio, self.shots, machine=self.machine, live=self.live,
                              should_stop=lambda run_id: run_id in self._stop).run(item)
            else:
                Runner(self.studio, self.shots, should_stop=lambda run_id: run_id in self._stop,
                       browse_factory=self._factory, live=self.live).run(item)

    def _failed(self, kind: str, item: int, err: Exception) -> None:
        text = str(err) or type(err).__name__
        traceback.print_exc()
        if kind == "uninstall":
            self.notes = (self.notes + [f"Removing an app from the phone stopped: {text}"])[-20:]
            return
        if kind == "prepare":
            self.studio.set_project_state(item, "failed", text)
            self.studio.say(item, "fail", f"Preparing stopped: {text}")
        else:
            self.studio.set_run_state(item, "failed", text)
            self.studio.close_results(item)
            run = self.studio.run(item)
            self.studio.say(run.project_id, "fail", f"The run stopped: {text}", item)

    def machine(self, project: Project) -> AbstractContextManager[Machine]:
        """A fresh test machine with the app of a desktop project in it."""
        if self._machine_factory is not None:
            return self._machine_factory(project)
        if self.lab is None:
            raise LabError("This hub has no test lab.")
        return Machine(self.lab.docker, template_of(project), app_file(self.folder, project))

    def _prepare(self, project_id: int) -> None:
        studio = self.studio
        project = studio.project(project_id)
        if project.kind == "android":
            self._prepare_android(project)
            return
        if project.kind != "web":
            self._prepare_desktop(project)
            return

        def say(text: str) -> None:
            studio.say(project_id, "explore", text)

        studio.set_project_state(project_id, "exploring", "Reading the pages of the app.")
        say(f"Opening {project.url} in a fresh browser.")
        seen: dict[str, list[Seen]] = {}
        try:
            with self._factory(project.url) as browse:
                pages = explore(browse, project.url, max_pages=project.max_pages or MAX_PAGES, say=say)
                if pages and project.login_user and project.may_change:
                    behind = inside.explore_inside(browse, project.url, pages, (project.login_user, project.login_secret),
                                                   max_pages=project.max_pages or inside.MAX_PAGES, say=say)
                    if behind is None:  # their cases and bugs stay until the login works again
                        behind = [snap for _url, _title, snap in studio.pages(project_id) if snap.get("login")]
                        if behind:
                            say(f"The {len(behind)} pages behind the login that were read before are kept, with their tests and bugs.")
                    elif behind and (others := studio.accounts(project_id)):
                        seen = access.compare(browse, project.url, pages, behind, project.login_user, others, say)
                    pages += behind
                elif pages and project.login_user:
                    say("The pages behind the login were not read: a login sends a form, and sending forms is off for this app.")
        except devtools.BrowserError as err:
            studio.set_project_state(project_id, "failed", str(err))
            say(f"The browser could not be used: {err}")
            return
        if not pages:
            studio.set_project_state(project_id, "failed", "No page of the app could be opened.")
            say("No page could be opened. Check the address, and that the app is running.")
            return
        if twins := plan.mark_twins(pages):
            say(f"{twins} page{'s are' if twins != 1 else ' is'} built like another one with other data. The tests open every page; the other checks "
                "are done on the first page of each kind.")
        studio.clear_pages(project_id)
        for page in pages:
            studio.save_page(project_id, str(page["url"]) + (" (logged in)" if page.get("login") else ""), str(page.get("title") or ""), page)
        studio.set_project_state(project_id, "planning", "Writing the test cases.")
        login = (project.login_user, project.login_secret) if project.login_user else None
        self._keep(project_id, plan.rule_cases(pages, login, buttons=project.may_change))
        for who, rows in seen.items():
            studio.save_access(project_id, rows, who)
        if written := self.write_access(project_id):
            studio.say(project_id, "plan", f"Wrote {written} test case{'s' if written != 1 else ''} for what other users must not see.")
        if self.ai_planner is not None:
            try:
                added = self.ai_planner(studio, project, pages)
                studio.say(project_id, "plan", f"The model added {added} test cases from your description." if added
                           else "The model added no test cases.")
            except Exception as err:  # noqa: BLE001 - the rule cases are still there
                studio.say(project_id, "fail", f"The model could not add cases: {err}")
        studio.set_project_state(project_id, "ready", "")
        studio.say(project_id, "ready", "The test plan is ready. Check the cases, then start a run.")


    def _keep(self, project_id: int, drafts: list[plan.Draft]) -> None:
        """Save the rule cases (a case that is there already keeps its number and history)."""
        studio = self.studio
        kept: set[int] = set()
        new = 0
        for draft in drafts:
            case, fresh = save_draft(studio, project_id, draft)
            kept.add(case.id)
            new += fresh
        retired = studio.retire_cases(project_id, "rule", kept)
        studio.say(project_id, "plan", f"Wrote {len(drafts)} test cases from the fixed QA rules"
                   + (f" ({new} new)" if new != len(drafts) else "")
                   + (f"; {retired} are no longer in the app and were retired (their open bugs wait for a retest)." if retired else "."))

    def write_access(self, project_id: int) -> int:
        return access.write_cases(self.studio, project_id, save_draft)

    def _prepare_desktop(self, project: Project) -> None:
        studio = self.studio

        def say(text: str) -> None:
            studio.say(project.id, "explore", text)

        studio.set_project_state(project.id, "exploring", "Starting the app in a test machine.")
        if self._machine_factory is None:
            check = self.lab.check(fresh=True) if self.lab is not None else {"server": {}, "why": "This hub has no test lab."}
            if not check["server"]:
                why = check["why"] or "Docker does not answer."
                studio.set_project_state(project.id, "failed", why)
                say(f"Desktop apps run in Docker test machines, and Docker cannot be used: {why}")
                return
        try:
            if self.lab is not None and self._machine_factory is None:
                self.lab.ensure(template_of(project), say)
            drafts = read_app(studio, project, self.machine, self.shots, say)
        except LabError as err:
            studio.set_project_state(project.id, "failed", str(err))
            say(f"The test machine could not be used: {err}")
            return
        studio.set_project_state(project.id, "planning", "Writing the test cases.")
        self._keep(project.id, drafts)
        studio.set_project_state(project.id, "ready", "")
        studio.say(project.id, "ready", "The test plan is ready. Check the cases, then start a run.")


    def _prepare_android(self, project: Project) -> None:
        studio = self.studio

        def say(text: str) -> None:
            studio.say(project.id, "explore", text)

        studio.set_project_state(project.id, "exploring", "Installing the app on the phone.")
        try:
            drafts = android.read_app(studio, project, self.android, self.folder, self.shots, say)
        except LabError as err:
            studio.set_project_state(project.id, "failed", str(err))
            say(f"The phone could not be used: {err}")
            return
        studio.set_project_state(project.id, "planning", "Writing the test cases.")
        self._keep(project.id, drafts)
        studio.set_project_state(project.id, "ready", "")
        studio.say(project.id, "ready", "The test plan is ready. Check the cases, then start a run.")


def save_draft(studio: Studio, project_id: int, draft: plan.Draft) -> tuple[Case, bool]:
    return studio.save_case(project_id, source=draft.source, feature=draft.feature, title=draft.title, kind=draft.kind,
                            priority=draft.priority, page_url=draft.page_url, steps=draft.steps, checks=draft.checks,
                            expected=draft.expected, test_data=draft.test_data, changes_data=draft.changes_data)


def add_draft(studio: Studio, project_id: int, draft: plan.Draft) -> None:
    studio.add_case(project_id, feature=draft.feature, title=draft.title, kind=draft.kind, priority=draft.priority,
                    page_url=draft.page_url, steps=draft.steps, checks=draft.checks, expected=draft.expected,
                    test_data=draft.test_data, changes_data=draft.changes_data, source=draft.source)
