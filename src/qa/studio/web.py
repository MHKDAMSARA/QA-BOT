"""The pages of the AI QA engineer in the hub.

Every page is built with qa.hubpages.el, so text from an app, a page or the model is
always shown as text. The pages load one script of the tool (/static/app.js) and
nothing else: their answers carry a policy that allows only that script and asks
for news only from the hub itself.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from qa import hubpages
from qa.browsercheck import find_browser
from qa.hubpages import Safe, el, join
from qa.lab.machines import APP_FILES, TEMPLATES, Lab, template_for
from qa.studio import xlsx
from qa.studio.desktop import app_file
from qa.upload import safe_name
from qa.studio.icons import art, icon
from qa.studio.db import BUG_STATES, DEVICES, Bug, Case, Project, Result, Run, Studio, StudioError
from qa.studio.run import describe
from qa.studio.worker import Worker

STUDIO_CSP = (
    "default-src 'none'; style-src 'self'; img-src 'self'; script-src 'self'; connect-src 'self'; "
    "manifest-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)
KIND_WORDS = {"positive": "Positive", "negative": "Negative", "boundary": "Boundary", "layout": "Layout",
              "access": "Accessibility", "speed": "Speed"}
STATE_WORDS = {"new": "New", "exploring": "Reading the app", "planning": "Writing test cases", "ready": "Ready", "failed": "Failed",
               "queued": "Waiting", "running": "Running", "done": "Done", "stopped": "Stopped", "passed": "Passed",
               "skipped": "Not run", "waiting": "Waiting", "blocked": "Blocked", "confirmed": "Confirmed", "fixed": "Fixed",
               "retest": "Retest", "closed": "Closed", "high": "High", "medium": "Medium", "low": "Low"}
_ID = r"(\d{1,9})"


@dataclass
class Answer:
    status: int = 200
    body: bytes = b""
    content_type: str = "text/html; charset=utf-8"
    headers: dict[str, str] = field(default_factory=dict)


def redirect(path: str) -> Answer:
    return Answer(303, headers={"Location": path})


def as_json(data: Any, status: int = 200) -> Answer:
    return Answer(status, json.dumps(data).encode("utf-8"), "application/json; charset=utf-8")


def pill(state: str, label: str | None = None) -> Safe:
    return el("span", label or STATE_WORDS.get(state, state.capitalize()), class_=f"pill {state}")


def when(iso: str) -> str:
    if not iso:
        return ""
    try:
        moment = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return iso
    return moment.strftime("%d %b %Y, %H:%M")


def seconds_between(start: str, end: str) -> int:
    try:
        a = datetime.fromisoformat(start.replace("Z", "+00:00"))
        b = datetime.fromisoformat(end.replace("Z", "+00:00"))
    except ValueError:
        return 0
    return max(0, int((b - a).total_seconds()))


def duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} s"
    return f"{seconds // 60} min {seconds % 60:02d} s" if seconds < 3600 else f"{seconds // 3600} h {seconds % 3600 // 60} min"


def heading(title: str, *, sub: object = "", back: tuple[str, str] | None = None, actions: list[Safe] | None = None,
            tile: str = "") -> Safe:
    top = el("a", icon("back"), back[0], href=back[1], class_="back") if back else Safe("")
    name = el("h1", title)
    left = el("div", top, el("div", el("span", icon(tile), class_="icon-tile"), el("div", name, el("p", sub) if sub else Safe("")),
                             class_="title-row") if tile else join([name, el("p", sub) if sub else Safe("")]))
    return el("div", left, el("div", *(actions or []), class_="actions-row"), class_="page-head")


def check_url(text: str) -> str:
    """A web address that can be tested, or an error."""
    text = text.strip()
    if text and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", text):
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:(?!\d)", text):  # another kind of address: javascript:, mailto:, data:
            raise StudioError("Give a web address that starts with http:// or https://, like https://my-app.example.")
        local = re.match(r"^(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(/|$)", text)
        text = ("http://" if local else "https://") + text
    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise StudioError("Give a web address that starts with http:// or https://, like https://my-app.example.")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path or "/", parts.query, ""))


def is_local(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost")


# --------------------------------------------------------------------------
# Machine checks
# --------------------------------------------------------------------------


def memory_gb() -> tuple[float, float] | None:
    """(total, free) memory in GB, or None when it cannot be read."""
    if os.name == "nt":
        import ctypes

        class _Status(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                        ("free", ctypes.c_ulonglong), ("page_total", ctypes.c_ulonglong), ("page_free", ctypes.c_ulonglong),
                        ("virtual_total", ctypes.c_ulonglong), ("virtual_free", ctypes.c_ulonglong), ("extended", ctypes.c_ulonglong)]

        status = _Status()
        status.length = ctypes.sizeof(_Status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
            return status.total / 1024**3, status.free / 1024**3
        return None
    try:
        info = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines() if ":" in line)
        return int(info["MemTotal"].split()[0]) / 1024**2, int(info["MemAvailable"].split()[0]) / 1024**2
    except (OSError, KeyError, ValueError):
        return None


def model_server(base_url: str, timeout: float = 2.0) -> list[str] | None:
    """The models of the local model server, or None when it does not answer."""
    try:
        with urllib.request.urlopen(base_url.rstrip("/") + "/api/tags", timeout=timeout) as answer:  # noqa: S310 - a fixed local address
            data = json.loads(answer.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
    return [str(m.get("name")) for m in data.get("models") or []]


# --------------------------------------------------------------------------
# The pages
# --------------------------------------------------------------------------


class StudioWeb:
    def __init__(self, studio: Studio, worker: Worker, folder: Path, *, model: str = "",
                 model_url: str = "http://127.0.0.1:11434", machine: Callable[[], dict[str, Any]] | None = None,
                 lab: Lab | None = None, uploads: Path | None = None) -> None:
        self.studio = studio
        self.worker = worker
        self.folder = folder
        self.lab = lab
        self.uploads = uploads or folder / "uploads"
        self.model = model
        self.model_url = model_url
        self._machine = machine

    # ---------------------------------------------------------------- frame

    def _page(self, title: str, body: Safe, csrf: str, active: str, head: Safe | None = None, status: int = 200) -> Answer:
        data = hubpages.page(title, body, csrf=csrf, active=active, script=True, head=head)
        return Answer(status, data, headers={"Content-Security-Policy": STUDIO_CSP})

    def _missing(self, csrf: str, what: str = "This page") -> Answer:
        return self._page("Not found", el("p", f"{what} does not exist.", class_="warn"), csrf, "", status=404)

    # -------------------------------------------------------------- routing

    def get(self, path: str, query: dict[str, str], csrf: str) -> Answer | None:
        try:
            if path == "/":
                return self._home(csrf, query.get("done", ""))
            if path == "/test/new":
                return self._new(csrf, kind=query.get("kind", ""))
            if path == "/bugs":
                return self._bugs(csrf, query.get("show", "open"))
            if path == "/machines":
                return self._machines(csrf)
            if m := re.fullmatch(rf"/p/{_ID}", path):
                return self._project(int(m[1]), csrf, query.get("done", ""))
            if m := re.fullmatch(rf"/p/{_ID}/pages", path):
                return self._pages(int(m[1]), csrf)
            if m := re.fullmatch(rf"/p/{_ID}/screen\.jpg", path):
                picture = self.folder / "shots" / "apps" / f"{int(m[1])}.jpg"
                if picture.is_file():
                    return Answer(200, picture.read_bytes(), "image/jpeg", {"Cache-Control": "no-cache"})
                return Answer(404, b"There is no picture.", "text/plain; charset=utf-8")
            if m := re.fullmatch(rf"/run/{_ID}", path):
                return self._run(int(m[1]), csrf)
            if m := re.fullmatch(rf"/run/{_ID}/r/{_ID}", path):
                return self._result(int(m[1]), int(m[2]), csrf)
            if m := re.fullmatch(rf"/run/{_ID}/report", path):
                return self._report(int(m[1]), csrf)
            if m := re.fullmatch(rf"/run/{_ID}/export\.xlsx", path):
                return self._export(int(m[1]))
            if m := re.fullmatch(rf"/bug/{_ID}", path):
                return self._bug(int(m[1]), csrf, query.get("done", ""))
            if m := re.fullmatch(rf"/api/project/{_ID}/feed", path):
                return self._feed(int(m[1]), _number(query.get("after", "0")))
            if m := re.fullmatch(rf"/api/run/{_ID}/live", path):
                return self._live(int(m[1]), _number(query.get("after", "0")))
            if m := re.fullmatch(rf"/shot/{_ID}/({_ID}-{_ID}\.jpg)", path):
                return self._shot(int(m[1]), m[2])
        except StudioError as err:
            return self._page("Not found", el("p", str(err), class_="warn"), csrf, "", status=404)
        return None

    def post(self, path: str, form: dict[str, str], csrf: str) -> Answer | None:
        try:
            if path == "/test/new":
                return self._create(form, csrf)
            if m := re.fullmatch(rf"/p/{_ID}/run", path):
                return self._start(int(m[1]), form)
            if m := re.fullmatch(rf"/p/{_ID}/prepare", path):
                project = self.studio.project(int(m[1]))
                self.worker.prepare(project.id)
                return redirect(f"/p/{project.id}")
            if m := re.fullmatch(rf"/p/{_ID}/delete", path):
                project = self.studio.project(int(m[1]))
                for run in self.studio.runs(project.id, limit=100000):
                    shutil.rmtree(self.folder / "shots" / str(run.id), ignore_errors=True)
                shutil.rmtree(self.folder / "apps" / str(project.id), ignore_errors=True)
                (self.folder / "shots" / "apps" / f"{project.id}.jpg").unlink(missing_ok=True)
                self.studio.delete_project(project.id)
                return redirect("/?done=" + urllib.parse.quote("The project was deleted."))
            if m := re.fullmatch(rf"/run/{_ID}/stop", path):
                run = self.studio.run(int(m[1]))
                self.worker.stop(run.id)
                return redirect(f"/run/{run.id}")
            if m := re.fullmatch(rf"/bug/{_ID}/state", path):
                bug = self.studio.set_bug_state(int(m[1]), form.get("state", ""))
                return redirect(f"/bug/{bug.id}?done=" + urllib.parse.quote(f"{bug.code} is now {STATE_WORDS[bug.state].lower()}."))
            if m := re.fullmatch(rf"/api/case/{_ID}", path):
                return self._edit_case(int(m[1]), form)
        except StudioError as err:
            if path.startswith("/api/"):
                return as_json({"ok": False, "error": str(err)}, 400)
            return self._page("Not done", el("p", str(err), class_="warn"), csrf, "", status=400)
        return None

    # ----------------------------------------------------------------- home

    def _home(self, csrf: str, done: str) -> Answer:
        projects = self.studio.projects()
        message = el("p", done[:200], class_="note") if done else Safe("")
        machine = self.machine()
        ready_parts = sum(1 for ok in (bool(machine["browser"]), machine["models"] is not None and self.model in (machine["models"] or []),
                                       bool(machine["adb"]), bool(machine["docker"])) if ok)
        runs = self.studio.runs(limit=500)
        bugs = self.studio.bugs(open_only=True)
        hero = el("section",
                  el("div", el("h1", "What do you want to test today?"),
                     el("p", "Pick the kind of app. QA Bot reads it, writes the test cases a QA engineer would write, runs them in a real "
                             "browser, and reports every bug with its steps and pictures.", class_="lead")),
                  el("div", el("a", el("b", str(len(runs))), el("span", "runs"), href="#recent"),
                     el("a", el("b", str(len(bugs))), el("span", "open bugs"), href="/bugs"),
                     el("a", el("b", str(ready_parts)), el("span", "of 4 test parts ready"), href="/machines"), class_="hero-stats"),
                  class_="hero")
        parts = [message, hero, self._types()]
        if projects:
            names = {p.id: p.name for p in projects}
            rows = []
            for project in projects:
                last = (self.studio.runs(project.id, limit=1) or [None])[0]
                counts = self.studio.counts(last.id) if last else {}
                open_bugs = len(self.studio.bugs(project.id, open_only=True))
                ran = counts.get("passed", 0) + counts.get("failed", 0)
                line = f"{len(self.studio.cases(project.id))} test cases · " + (f"run {last.number} · {when(last.started_at or last.created_at)}" if last else "no run yet")
                rows.append(el("a",
                               el("span", icon("globe" if project.kind == "web" else "window"), class_="icon-tile"),
                               el("div", el("b", project.name), el("span", line, class_="small"),
                                  el("progress", value=str(counts.get("passed", 0)), max=str(max(1, ran))) if ran else Safe(""), class_="grow"),
                               el("div", el("span", f"{round(100 * counts['passed'] / ran)}%" if ran else "-"),
                                  pill("high", f"{open_bugs} open bugs" if open_bugs != 1 else "1 open bug") if open_bugs else pill(project.state), class_="proj-end"),
                               href=f"/p/{project.id}", class_="proj"))
            recent = self.studio.runs(limit=6)
            run_rows = [el("tr", el("td", el("a", f"{names.get(r.project_id, '?')} · run {r.number}", href=f"/run/{r.id}")),
                           el("td", pill(r.state)), el("td", ", ".join(r.devices), class_="hide-sm"),
                           el("td", when(r.started_at or r.created_at), class_="faint hide-sm"))
                        for r in recent]
            parts.append(el("div",
                            el("section", el("div", el("h2", "Projects"), el("a", icon("plus"), "New test", href="/test/new", class_="btn small soft"),
                                             class_="card-head"), el("div", *rows, class_="proj-list"), class_="panel"),
                            el("section", el("div", el("h2", "Recent runs", id="recent"), class_="card-head"),
                               el("div", el("table", el("thead", el("tr", el("th", "Run"), el("th", "State"), el("th", "Screens", class_="hide-sm"),
                                                         el("th", "Started", class_="hide-sm"))), el("tbody", *run_rows)), class_="scroll-x") if run_rows else el("p", "No run yet. Open a project and click Run all tests.", class_="faint"),
                               class_="panel"),
                            class_="grid-2"))
        else:
            parts.append(el("section", el("h2", "Test your first app"),
                            el("p", "Give QA Bot the address of a web app that runs now, on this computer or on the internet. "
                                    "Nothing is sent before you start a run, and forms are sent only when you say the app is yours."),
                            el("div", el("a", icon("plus"), "New test", href="/test/new", class_="btn primary"),
                               el("a", icon("audit"), "Website audit (read-only)", href="/new", class_="btn"), class_="actions-row"),
                            class_="panel empty"))
        return self._page("Projects", join(parts), csrf, "/", Safe(""))

    def _types(self) -> Safe:
        browser = bool(self.machine()["browser"])
        docker = self.lab.ready() if self.lab is not None else False

        def card(kind: str, title: str, text: str, ready: bool, why: str, go: str, href: str, note: str) -> Safe:
            state = pill("ready", "Ready") if ready else pill("off", why)
            inner = [el("div", art(kind), class_="art"), el("div", el("b", title), state, class_="row"), el("p", text),
                     el("span", go, icon("arrow"), class_="go") if ready else el("span", note, class_="small")]
            return el("a", *inner, href=href, class_="type") if ready else el("div", *inner, class_="type off")
        return el("div",
                  card("web", "Web app", "Websites and web apps, on desktop, tablet and phone screens.", browser, "No browser",
                       "Test a web app", "/test/new", "Install Edge, Chrome or Chromium"),
                  card("tablet", "Tablet", "Web apps at tablet size (820 × 1180). Pick the tablet screen in a new test.", browser,
                       "No browser", "Test on a tablet", "/test/new", "Install Edge, Chrome or Chromium"),
                  card("mobile", "Mobile app", "Android apps (.apk), installed on Android in a container.", False, "Needs Android",
                       "", "", "Needs Android in Docker on a Linux server"),
                  card("desktop", "Desktop app", "Linux programs, and Windows programs (.exe) in Wine, in a sealed test machine.",
                       docker, "Needs Docker", "Test a desktop app", "/test/new?kind=desktop", "Start Docker to test desktop apps"),
                  class_="types")

    # ------------------------------------------------------------- new test

    def _new(self, csrf: str, problem: str = "", values: dict[str, str] | None = None, *, kind: str = "") -> Answer:
        if kind == "desktop":
            return self._new_desktop(csrf, problem, values)
        v = values or {}
        devices = set(v.get("devices", "desktop,phone").split(","))
        sizes = {"desktop": "1366 × 900", "tablet": "820 × 1180", "phone": "390 × 844"}
        device_icons = {"desktop": "laptop", "tablet": "tablet", "phone": "phone"}

        def part(n: int, title: str, ic: str, *children: object) -> Safe:
            return el("section", el("div", el("h2", el("span", icon(ic), class_="icon-tile"), f"{n}. {title}"), class_="card-head"), *children, class_="panel")
        body = join([
            el("p", problem, class_="warn") if problem else Safe(""),
            hubpages.form("/test/new", csrf,
                part(1, "Your app", "globe",
                     el("label", "Web address", for_="url"),
                     el("input", type="url", name="url", id="url", value=v.get("url", ""), placeholder="https://my-app.example", required=True),
                     el("p", "A web app that runs now: on this computer (http://localhost:3000) or on the internet.", class_="hint"),
                     el("label", "Name (optional)", for_="name"),
                     el("input", type="text", name="name", id="name", value=v.get("name", ""), maxlength="60")),
                part(2, "Tell QA Bot about your app", "sparkle",
                     el("label", "What does the app do?", for_="about"),
                     el("textarea", v.get("about", ""), name="about", id="about", maxlength="2000",
                        placeholder="For example: a hotel website. Guests search for rooms by date and book one with their name and email."),
                     el("p", "Write it the way you would tell a new QA engineer. The local AI model reads it and adds test cases for these journeys.", class_="hint")),
                part(3, "Test account (optional)", "lock",
                     el("p", "For apps with a login. The password is only typed into the login form. It never goes to the AI model and is never "
                             "shown in a report.", class_="hint"),
                     el("div",
                        el("div", el("label", "User name or email", for_="user"), el("input", type="text", name="user", id="user", value=v.get("user", ""), autocomplete="off")),
                        el("div", el("label", "Password", for_="secret"), el("input", type="password", name="secret", id="secret", autocomplete="new-password")),
                        class_="field-row")),
                part(4, "Screens and permission", "shield",
                     el("div", *[el("label", el("input", type="checkbox", name=f"device_{d}", value="1", checked=d in devices),
                                    icon(device_icons[d]), f" {d.capitalize()} · {sizes[d]}", class_="check") for d in DEVICES], class_="device-picks"),
                     el("label", el("input", type="checkbox", name="may_change", value="1", checked=v.get("may_change") == "1"),
                        el("span", el("b", "This app is mine, or I am allowed to test it. QA Bot may send its forms."),
                           el("span", " Without this, only read-only checks run: pages, links, layout, speed and field limits. "
                                      "Test a copy of your app, not the live one, when forms change real data.", class_="faint")),
                        class_="check consent")),
                el("div", el("button", icon("play"), "Read the app and write the test plan", type="submit", class_="primary"), class_="actions-row"),
            ),
        ])
        return self._page("New test", body, csrf, "/", heading("New test", back=("Projects", "/"),
                                                                sub="QA Bot reads your app first and writes the test plan. Nothing runs before you start a run."))

    def _new_desktop(self, csrf: str, problem: str = "", values: dict[str, str] | None = None) -> Answer:
        v = values or {}
        check = self.lab.check() if self.lab is not None else {"server": {}, "why": "This hub has no test lab."}

        def part(n: int, title: str, ic: str, *children: object) -> Safe:
            return el("section", el("div", el("h2", el("span", icon(ic), class_="icon-tile"), f"{n}. {title}"), class_="card-head"), *children, class_="panel")
        docker = el("p", "Docker is ready: " + ", ".join(f"{k} {v}" for k, v in check["server"].items() if v), class_="note") if check["server"] else \
            el("p", f"Desktop apps run in Docker test machines, and Docker cannot be used now: {check['why']}", class_="warn")
        body = join([
            el("p", problem, class_="warn") if problem else Safe(""),
            docker,
            hubpages.form("/test/new", csrf,
                el("input", type="hidden", name="kind", value="desktop"),
                part(1, "Your app", "window",
                     el("label", "The app file", for_="app"),
                     el("input", type="file", name="app", id="app", required=True, accept=",".join(e for k in APP_FILES.values() for e in k)),
                     el("p", f"A Windows program ({', '.join(APP_FILES['windows'])}) runs in Wine; a Linux program "
                             f"({', '.join(APP_FILES['linux'])}) runs as it is. At most 400 MB.", class_="hint"),
                     el("label", "Name (optional)", for_="name"),
                     el("input", type="text", name="name", id="name", value=v.get("name", ""), maxlength="60")),
                part(2, "Tell QA Bot about your app", "sparkle",
                     el("label", "What does the app do?", for_="about"),
                     el("textarea", v.get("about", ""), name="about", id="about", maxlength="2000",
                        placeholder="For example: a contact book. You add a person with a name and an email, and save it."),
                     el("p", "Write it the way you would tell a new QA engineer.", class_="hint")),
                part(3, "Where it runs", "shield",
                     el("p", "Every test case starts a new test machine: Linux with a 1280 × 800 screen, no network, at most 2 CPUs and "
                             "2 GB of memory, and a user without rights. The app cannot reach this computer or the internet, and the machine "
                             "is deleted after the test. QA Bot reads the screen with OCR and clicks like a person.", class_="hint")),
                el("div", el("button", icon("play"), "Start the app and write the test plan", type="submit", class_="primary",
                             disabled=not check["server"]), class_="actions-row"),
                enctype="multipart/form-data",
            ),
        ])
        return self._page("New test", body, csrf, "/", heading("New test: a desktop app", back=("Projects", "/"), tile="window",
                                                                sub="QA Bot starts your app in a sealed test machine, reads its screen and writes the test plan."))

    def _create_desktop(self, form: dict[str, str], csrf: str) -> Answer:
        values = {"name": form.get("name", "")[:60], "about": form.get("about", "")[:2000]}
        sent = Path(form.get("_upload", ""))
        name = safe_name(form.get("_upload_name", ""))
        if not form.get("_upload") or sent.resolve().parent != self.uploads.resolve() or not sent.is_file():
            return self._new_desktop(csrf, "Choose the file of your app.", values)
        template = template_for(name)
        if template is None:
            return self._new_desktop(csrf, f"QA Bot cannot run a {Path(name).suffix or 'file without an ending'}. "
                                           f"Send one of: {', '.join(e for k in APP_FILES.values() for e in k)}.", values)
        if sent.stat().st_size == 0:
            return self._new_desktop(csrf, "The file is empty.", values)
        project = self.studio.add_project(name=values["name"].strip() or Path(name).stem[:60], url=f"app:{name}",
                                          description=values["about"].strip(), devices=["desktop"], may_change=True, kind=template.name)
        target = app_file(self.folder, project)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(sent), target)
        self.worker.prepare(project.id)
        return redirect(f"/p/{project.id}")

    def _create(self, form: dict[str, str], csrf: str) -> Answer:
        if form.get("kind") == "desktop" or form.get("_upload"):
            return self._create_desktop(form, csrf)
        values = {"url": form.get("url", "")[:500], "name": form.get("name", "")[:60], "about": form.get("about", "")[:2000],
                  "user": form.get("user", "")[:200], "may_change": form.get("may_change", ""),
                  "devices": ",".join(d for d in DEVICES if form.get(f"device_{d}"))}
        try:
            url = check_url(values["url"])
        except StudioError as err:
            return self._new(csrf, str(err), values)
        devices = [d for d in DEVICES if form.get(f"device_{d}")] or ["desktop"]
        name = values["name"].strip() or (urllib.parse.urlsplit(url).hostname or "My app")
        project = self.studio.add_project(name=name, url=url, description=values["about"].strip(), devices=devices,
                                          may_change=form.get("may_change") == "1", login_user=values["user"].strip(),
                                          login_secret=form.get("secret", "")[:200])
        self.worker.prepare(project.id)
        return redirect(f"/p/{project.id}")

    # -------------------------------------------------------------- project

    def _project(self, project_id: int, csrf: str, done: str) -> Answer:
        project = self.studio.project(project_id)
        cases = self.studio.cases(project.id)
        runs = self.studio.runs(project.id, limit=20)
        bugs = self.studio.bugs(project.id, open_only=True)
        busy = project.state in ("exploring", "planning")
        latest = self._latest_results(runs[0].id) if runs else {}
        actions = [
            hubpages.form(f"/p/{project.id}/run", csrf, el("button", icon("play"), "Run all tests", type="submit", class_="primary",
                                                            disabled=busy or not any(c.enabled for c in cases)), class_="inline"),
            hubpages.form(f"/p/{project.id}/prepare", csrf, el("button", icon("refresh"), "Read the app again", type="submit", disabled=busy), class_="inline",
                          data_confirm="Read the app again? The cases are written again; their numbers, your changes and the old results stay."),
            hubpages.form(f"/p/{project.id}/delete", csrf, el("button", icon("trash"), "Delete", type="submit", class_="danger"), class_="inline",
                          data_confirm=f"Delete {project.name}, with its runs, pictures and bugs?"),
        ]
        if project.kind == "web":
            sub = join([el("a", project.url, href=project.url, rel="noreferrer noopener", target="_blank"), " · ", pill(project.state), " · ",
                        pill("info", "Sends forms") if project.may_change else pill("off", "Read-only")])
        else:
            sub = join([el("span", project.url.removeprefix("app:"), class_="code"), " · ", pill(project.state), " · ",
                        pill("info", TEMPLATES[project.kind].title)])
        head = heading(project.name, sub=sub, back=("Projects", "/"), actions=actions, tile="globe" if project.kind == "web" else "window")
        parts: list[Safe] = [el("p", done[:200], class_="note") if done else Safe("")]
        if busy or project.state == "failed" or not cases:
            parts.append(el("section",
                            el("div", el("h2", icon("sparkle"), "Reading the app" if busy else "Preparing stopped" if project.state == "failed" else "Not ready"),
                               el("span", project.note or "", data_state=True, class_="small"), class_="card-head"),
                            el("ol", class_="feed"), class_="panel", data_feed=f"/api/project/{project.id}/feed"))
        features = sorted({c.feature for c in cases})
        pages = len(self.studio.pages(project.id))
        parts.append(el("div",
                        el("div", el("b", str(len(cases))), el("span", "test cases"), class_="stat"),
                        el("div", el("b", str(pages)), el("span", "pages read" if project.kind == "web" else "screens read"), class_="stat"),
                        el("div", el("b", str(len(runs))), el("span", "runs"), class_="stat"),
                        el("div", el("b", str(len(bugs))), el("span", "open bugs"), class_="stat bad" if bugs else "stat"),
                        class_="stats"))
        if cases:
            rows = [self._case_row(n, case, latest.get(case.id)) for n, case in enumerate(cases, start=1)]
            letters = el("tr", el("th", "", class_="rn"), *[el("th", chr(65 + i)) for i in range(9)], class_="letters")
            heads = el("tr", el("th", "#", class_="rn"), *[el("th", h) for h in ("ID", "Feature", "Test case", "Type", "Priority", "Expected result",
                                                                                  "Test data", "Last result", "On")], class_="heads")
            tools = el("div",
                       el("input", type="text", placeholder="Find a test case", data_find=True, aria_label="Find a test case"),
                       el("select", el("option", "All features", value=""), *[el("option", f, value=f) for f in features], data_feature=True, aria_label="Feature"),
                       el("span", el("span", str(len(cases)), data_shown=True), " shown · double-click a cell to edit · Enter saves · Esc cancels", class_="small"),
                       class_="sheet-tools")
            sheet = el("div", el("table", el("thead", letters, heads), el("tbody", *rows), class_="sheet"), class_="sheet-box")
            parts.append(el("section",
                            el("div", el("h2", el("span", icon("grid"), class_="icon-tile"), "Test cases"),
                               el("div", el("span", f"{sum(c.source == 'rule' for c in cases)} from the QA rules · {sum(c.source == 'ai' for c in cases)} from the AI model",
                                            class_="small"), el("a", icon("eye"), "Pages read" if project.kind == "web" else "Screen read", href=f"/p/{project.id}/pages",
                                                 class_="btn small soft"), class_="actions-row"),
                               class_="card-head"),
                            tools, sheet, class_="panel"))
        if runs:
            run_rows = []
            for run in runs:
                counts = self.studio.counts(run.id)
                ran = counts["passed"] + counts["failed"]
                run_rows.append(el("tr", el("td", el("a", f"Run {run.number}", href=f"/run/{run.id}")), el("td", pill(run.state)),
                                   el("td", f"{counts['passed']} passed, {counts['failed']} failed" + (f", {counts['skipped']} not run" if counts["skipped"] else "")),
                                   el("td", el("progress", value=str(counts["passed"]), max=str(max(1, ran))), class_="hide-sm"),
                                   el("td", ", ".join(run.devices), class_="hide-sm"), el("td", when(run.started_at or run.created_at), class_="faint hide-sm")))
            run_table = el("div", el("table", el("thead", el("tr", el("th", "Run"), el("th", "State"), el("th", "Results"), el("th", "Passed", class_="hide-sm"),
                                                                  el("th", "Screens", class_="hide-sm"), el("th", "Started", class_="hide-sm"))),
                                  el("tbody", *run_rows)), class_="scroll-x")
            parts.append(el("section", el("div", el("h2", el("span", icon("play"), class_="icon-tile"), "Runs"), class_="card-head"), run_table, class_="panel"))
        if bugs:
            parts.append(el("section", el("div", el("h2", el("span", icon("bug"), class_="icon-tile bad"), "Open bugs"),
                                             el("a", "All bugs", href="/bugs", class_="small"), class_="card-head"),
                            self._bug_table(bugs, {project.id: project.name}, with_project=False, boxed=False), class_="panel"))
        return self._page(project.name, join(parts), csrf, "/", head)

    def _latest_results(self, run_id: int) -> dict[int, str]:
        found: dict[int, str] = {}
        for result in self.studio.results(run_id):
            old = found.get(result.case_id)
            if old != "failed":
                found[result.case_id] = result.state if old is None or result.state == "failed" else old
        return found

    def _case_row(self, n: int, case: Case, last: str | None) -> Safe:
        source = el("span", "AI", class_="src", title="Written by the AI model") if case.source == "ai" else Safe("")
        return el("tr",
                  el("td", str(n), class_="rn"),
                  el("td", case.code, class_="code"),
                  el("td", case.feature),
                  el("td", el("span", case.title), source, data_edit="title"),
                  el("td", el("span", KIND_WORDS.get(case.kind, case.kind), class_=f"kind {case.kind}")),
                  el("td", case.priority, data_edit="priority"),
                  el("td", case.expected, data_edit="expected"),
                  el("td", case.test_data or "-"),
                  el("td", pill(last) if last else el("span", "-", class_="faint")),
                  el("td", el("input", type="checkbox", checked=case.enabled, data_enable=True, aria_label=f"Run {case.code}")),
                  data_case=str(case.id), data_feature=case.feature, class_="" if case.enabled else "off")

    def _edit_case(self, case_id: int, form: dict[str, str]) -> Answer:
        name, value = form.get("field", ""), form.get("value", "")
        if name == "enabled":
            case = self.studio.update_case(case_id, enabled=value == "1")
            return as_json({"ok": True, "value": "1" if case.enabled else "0"})
        if name == "priority":
            value = value.strip().lower()
        case = self.studio.update_case(case_id, **{name: value})
        return as_json({"ok": True, "value": getattr(case, name)})

    def _pages(self, project_id: int, csrf: str) -> Answer:
        project = self.studio.project(project_id)
        if project.kind != "web":
            return self._screen(project, csrf)
        rows = []
        for url, title, snap in self.studio.pages(project.id):
            forms = snap.get("forms") or []
            rows.append(el("tr", el("td", el("b", title or "(no title)"), el("span", url, class_="sub")),
                           el("td", str(len(forms)), class_="num"),
                           el("td", str(sum(len(f.get("fields") or []) for f in forms)), class_="num"),
                           el("td", str(len(snap.get("links") or [])), class_="num"),
                           el("td", ", ".join(h for h in snap.get("headings") or [])[:120] or "-", class_="faint")))
        body = el("div", el("table", el("thead", el("tr", el("th", "Page"), el("th", "Forms", class_="num"), el("th", "Fields", class_="num"),
                                                       el("th", "Links", class_="num"), el("th", "Headings"))), el("tbody", *rows)), class_="table-box")
        return self._page("Pages read", body, csrf, "/", heading("Pages read", back=(project.name, f"/p/{project.id}"),
                                                                  sub="What QA Bot found when it read the app (only by opening pages, never by sending forms)."))

    def _screen(self, project: Project, csrf: str) -> Answer:
        found = self.studio.pages(project.id)
        data = found[0][2] if found else {}
        picture = self.folder / "shots" / "apps" / f"{project.id}.jpg"
        shot = el("a", el("img", src=f"/p/{project.id}/screen.jpg", alt="The first screen of the app", class_="shot-big"),
                  href=f"/p/{project.id}/screen.jpg", target="_blank") if picture.is_file() else el("p", "No picture.", class_="faint")
        facts = el("dl",
                   el("dt", "Window"), el("dd", data.get("title") or "-"),
                   el("dt", "Buttons"), el("dd", ", ".join(data.get("buttons") or []) or "-"),
                   el("dt", "Fields"), el("dd", ", ".join(data.get("fields") or []) or "-"),
                   el("dt", "Windows"), el("dd", str(len(data.get("windows") or []))),
                   class_="kv")
        body = el("div",
                  el("section", el("div", el("h2", "The first screen"), class_="card-head"), shot, class_="panel"),
                  el("div", el("section", el("div", el("h2", "What QA Bot found"), class_="card-head"), facts, class_="panel"),
                     el("section", el("div", el("h2", "Text on the screen (OCR)"), class_="card-head"),
                        el("pre", "\n".join(data.get("lines") or []) or data.get("log") or "-"), class_="panel")),
                  class_="grid-2")
        return self._page("Screen read", body, csrf, "/", heading("Screen read", back=(project.name, f"/p/{project.id}"),
                                                                   sub="What QA Bot saw when it started the app in a test machine."))

    def _start(self, project_id: int, form: dict[str, str]) -> Answer:
        project = self.studio.project(project_id)
        if project.state in ("exploring", "planning"):
            raise StudioError("The app is still being read. Wait until the test plan is ready.")
        if not self.studio.cases(project.id, enabled_only=True):
            raise StudioError("There is no test case to run. Read the app again, or turn some cases on.")
        run_id = self.worker.run(project.id, project.devices)
        return redirect(f"/run/{run_id}")

    # ------------------------------------------------------------------ run

    def _run(self, run_id: int, csrf: str) -> Answer:
        run = self.studio.run(run_id)
        project = self.studio.project(run.project_id)
        counts = self.studio.counts(run.id)
        title = f"{project.name} · run {run.number}"
        back = (project.name, f"/p/{project.id}")
        if run.state in ("queued", "running"):
            stop = hubpages.form(f"/run/{run.id}/stop", csrf, el("button", icon("stop"), "Stop", type="submit", class_="danger"), class_="inline",
                                 data_confirm="Stop this run? The results so far are kept.")
            done = counts["passed"] + counts["failed"] + counts["skipped"] + counts["blocked"]
            device = run.devices[0] if run.devices else "desktop"
            frame = el("div",
                       el("div", el("i"), el("i"), el("i"), el("span", project.url if project.kind == "web" else
                                                                 f"{project.url.removeprefix('app:')} · {TEMPLATES[project.kind].title} test machine"),
                          class_="chrome"),
                       el("div", class_="notch"),
                       el("div", el("img", alt="The screen of the test browser", data_shot=True, hidden=True),
                          el("p", "The first picture comes with the first step.", class_="faint", data_noshot=True), class_="screen"),
                       class_=f"device {device}", data_device=True)
            body = el("div",
                      el("section", el("div", el("h2", el("span", "LIVE", class_="pill live"), el("span", "Starting…", data_now=True)), class_="card-head"),
                         frame, el("p", "", data_step=True, class_="now-line"), class_="panel stage"),
                      el("section",
                         el("div", el("h2", "Progress"), el("span", el("span", str(done), data_count="done"), " of ",
                                                            el("span", str(counts["total"]), data_count="total"), " results", class_="small"), class_="card-head"),
                         el("progress", value=str(done), max=str(max(1, counts["total"]))),
                         el("div", el("span", icon("check"), el("b", str(counts["passed"]), data_count="passed"), " passed", class_="pill passed plain"),
                            el("span", icon("x"), el("b", str(counts["failed"]), data_count="failed"), " failed", class_="pill failed plain"),
                            el("span", icon("blocked"), el("b", str(counts["skipped"]), data_count="skipped"), " not run", class_="pill skipped plain"),
                            class_="counts"),
                         el("h3", "What QA Bot is doing"),
                         el("ol", class_="feed"),
                         class_="panel"),
                      class_="live-grid", data_live=f"/api/run/{run.id}/live")
            where = f"On {', '.join(run.devices)}" if project.kind == "web" else f"A fresh {TEMPLATES[project.kind].title} machine for each case"
            return self._page(title, body, csrf, "/", heading(title, back=back, sub=f"{where} · started {when(run.started_at or run.created_at)}",
                                                              actions=[stop], tile="play"))
        return self._summary(run, project, counts, csrf, title, back)

    def _summary(self, run: Run, project: Project, counts: dict[str, int], csrf: str, title: str, back: tuple[str, str]) -> Answer:
        cases = {c.id: c for c in self.studio.cases(project.id, retired=True)}
        results = self.studio.results(run.id)
        ran = counts["passed"] + counts["failed"]
        rate = round(100 * counts["passed"] / ran) if ran else 0
        new_bugs = [b for b in self.studio.bugs(project.id) if b.first_run_id == run.id]
        open_bugs = self.studio.bugs(project.id, open_only=True)
        high = [b for b in open_bugs if b.severity == "high"]
        verdict = ("Not ready", "bad", f"{len(high)} high bug{'s are' if len(high) > 1 else ' is'} open.") if high else \
            ("Ready, with bugs", "warn", f"{len(open_bugs)} open bug{'s' if len(open_bugs) != 1 else ''}, none of them high.") if open_bugs else \
            ("Ready", "good", "No open bugs.")
        if run.state != "done":
            verdict = (STATE_WORDS.get(run.state, run.state), "warn", run.note or "The run did not finish.")
        actions = [el("a", icon("download"), "Excel", href=f"/run/{run.id}/export.xlsx", class_="btn"),
                   el("a", icon("report"), "Report", href=f"/run/{run.id}/report", class_="btn"),
                   hubpages.form(f"/p/{project.id}/run", csrf, el("button", icon("refresh"), "Run again", type="submit", class_="primary"), class_="inline")]
        took = seconds_between(run.started_at, run.ended_at)
        stats = el("div",
                   el("div", el("b", f"{rate}%"), el("span", f"passed ({counts['passed']} of {ran})"), class_="stat good" if rate == 100 else "stat"),
                   el("div", el("b", str(counts["failed"])), el("span", "failed"), class_="stat bad" if counts["failed"] else "stat"),
                   el("div", el("b", str(counts["skipped"] + counts["blocked"])), el("span", "not run"), class_="stat"),
                   el("div", el("b", str(len(new_bugs))), el("span", "new bugs"), class_="stat bad" if new_bugs else "stat"),
                   el("div", el("b", verdict[0]), el("span", verdict[2]), class_=f"stat verdict {verdict[1]}"),
                   class_="stats")
        by_feature: dict[str, Counter[str]] = {}
        by_device: dict[str, Counter[str]] = {}
        for result in results:
            case = cases.get(result.case_id)
            if case is None:
                continue
            by_feature.setdefault(case.feature, Counter())[result.state] += 1
            by_device.setdefault(result.device, Counter())[result.state] += 1
        device_icons = {"desktop": "laptop", "tablet": "tablet", "phone": "phone"}

        def breakdown(name: str, data: dict[str, Counter[str]]) -> Safe:
            rows = []
            for key, c in data.items():
                total = c["passed"] + c["failed"]
                label = el("span", icon(device_icons.get(key, "globe")), " ", key.capitalize()) if name == "Device" else key
                rows.append(el("tr", el("td", label),
                               el("td", el("progress", value=str(c["passed"]), max=str(max(1, total)))),
                               el("td", f"{c['passed']} of {total}", class_="num"),
                               el("td", el("span", f"{c['failed']} failed", class_="pill failed") if c["failed"] else el("span", "all passed", class_="pill passed"))))
            return el("section", el("div", el("h2", f"By {name.lower()}"), class_="card-head"),
                      el("table", el("thead", el("tr", el("th", name), el("th", "Passed"), el("th", "", class_="num"), el("th", ""))), el("tbody", *rows)),
                      class_="panel")
        result_rows = []
        for result in sorted(results, key=lambda r: ({"failed": 0, "passed": 2}.get(r.state, 1), r.id)):
            case = cases.get(result.case_id)
            if case is None:
                continue
            result_rows.append(el("tr", el("td", case.code, class_="code"),
                                  el("td", el("a", case.title, href=f"/run/{run.id}/r/{result.id}"), el("span", case.feature, class_="sub")),
                                  el("td", result.device), el("td", pill(result.state)), el("td", result.actual, class_="muted hide-sm"),
                                  el("td", self._bug_link(result.bug_id))))
        body = join([
            el("p", f"This run {STATE_WORDS.get(run.state, run.state).lower()}: {run.note}", class_="warn") if run.state in ("failed", "stopped") else Safe(""),
            stats,
            el("div", breakdown("Feature", by_feature), breakdown("Device", by_device), class_="grid-2"),
            el("section", el("div", el("h2", el("span", icon("bug"), class_="icon-tile bad"), "New bugs"), class_="card-head"),
               self._bug_table(new_bugs, {project.id: project.name}, with_project=False, boxed=False), class_="panel") if new_bugs else Safe(""),
            el("section", el("div", el("h2", el("span", icon("list"), class_="icon-tile"), "Every result"), class_="card-head"),
               el("div", el("table", el("thead", el("tr", el("th", "ID"), el("th", "Test case"), el("th", "Screen"), el("th", "Result"),
                                                         el("th", "Actual result", class_="hide-sm"), el("th", "Bug"))), el("tbody", *result_rows)),
                  class_="scroll-x"), class_="panel"),
        ])
        sub = f"{', '.join(run.devices)} · {when(run.started_at)} · {duration(took)}" if took else ", ".join(run.devices)
        return self._page(title, body, csrf, "/", heading(title, back=back, sub=sub, actions=actions, tile="report"))

    def _bug_link(self, bug_id: int | None) -> Safe:
        if not bug_id:
            return el("span", "-", class_="faint")
        try:
            bug = self.studio.bug(bug_id)
        except StudioError:
            return el("span", "-", class_="faint")
        return el("a", bug.code, href=f"/bug/{bug.id}", class_="code")

    def _steps(self, result: Result) -> Safe:
        items = []
        for step in self.studio.steps(result.id):
            shot = el("a", el("img", src=f"/shot/{step.picture}", alt=f"The screen after step {step.n}", loading="lazy"),
                      href=f"/shot/{step.picture}", target="_blank", class_="shot", title="Open the picture") if step.picture else Safe("")
            items.append(el("li", el("div", el("span", step.text), shot), class_=step.state))
        return el("ol", *items, class_="steps")

    def _result(self, run_id: int, result_id: int, csrf: str) -> Answer:
        run = self.studio.run(run_id)
        result = self.studio.result(result_id)
        if result.run_id != run.id:
            raise StudioError("This result does not exist.")
        case = self.studio.case(result.case_id)
        project = self.studio.project(run.project_id)
        facts = el("dl",
                   el("dt", "Feature"), el("dd", case.feature),
                   el("dt", "Type"), el("dd", f"{KIND_WORDS.get(case.kind, case.kind)}, {case.priority} priority"),
                   el("dt", "Screen"), el("dd", result.device),
                   el("dt", "Test data"), el("dd", case.test_data or "-"),
                   el("dt", "Tries"), el("dd", str(result.tries)),
                   el("dt", "Bug"), el("dd", self._bug_link(result.bug_id)),
                   class_="kv")
        body = join([
            el("div", el("div", el("b", "Expected"), case.expected),
               el("div", el("b", "Actual"), result.actual or "-", class_="bad" if result.state == "failed" else "plain" if result.state != "passed" else ""),
               class_="ea"),
            el("div", el("section", el("div", el("h2", "Steps"), class_="card-head"), self._steps(result), class_="panel"),
               el("div", el("section", el("div", el("h2", "Details"), class_="card-head"), facts, class_="panel"), self._evidence(result.evidence or {})),
               class_="grid-2"),
        ])
        title = f"{case.code} · {case.title}"
        return self._page(title, body, csrf, "/", heading(title, back=(f"Run {run.number}", f"/run/{run.id}"),
                                                          sub=join([pill(result.state), f" · {project.name} · {result.device}"])))

    def _evidence(self, evidence: dict[str, Any]) -> Safe:
        rows = []
        names = {"script_errors": "Script errors", "failed_files": "Files that could not be loaded", "sent": "Data sent",
                 "answers": "Answers of the server", "blocked": "Blocked by the network guard",
                 "log": "What the app wrote", "windows": "Windows on the screen", "screen_text": "Text on the screen (OCR)"}
        if "screen_text" in evidence:
            rows = [el("p", str(evidence.get("machine", "")), class_="small")]
            for key in ("log", "windows", "screen_text"):
                values = evidence.get(key) or []
                if values:
                    rows.append(el("div", el("h3", names[key]), el("pre", "\n".join(str(v) for v in values))))
            if not evidence.get("windows"):
                rows.append(el("p", "At the end no window of the app was on the screen."
                                    + ("" if evidence.get("log") else " The app wrote nothing."), class_="faint"))
            return el("section", el("div", el("h2", el("span", icon("window"), class_="icon-tile"), "What the test machine saw"),
                                    class_="card-head"), *rows, class_="panel")
        for key, label in names.items():
            values = evidence.get(key) or []
            if values:
                rows.append(el("div", el("h3", label), el("pre", "\n".join(str(v) for v in values))))
        return el("section", el("div", el("h2", el("span", icon("network"), class_="icon-tile"), "What the browser saw"), class_="card-head"),
                  *(rows or [el("p", "No script errors, no failed files.", class_="faint")]), class_="panel")

    def _report(self, run_id: int, csrf: str) -> Answer:
        run = self.studio.run(run_id)
        project = self.studio.project(run.project_id)
        counts = self.studio.counts(run.id)
        cases = {c.id: c for c in self.studio.cases(project.id)}
        bugs = [b for b in self.studio.bugs(project.id) if b.last_run_id == run.id or b.first_run_id == run.id]
        ran = counts["passed"] + counts["failed"]
        failed = [r for r in self.studio.results(run.id) if r.state == "failed"]
        body = join([
            el("div", el("button", "Print or save as PDF", type="button", data_print=True, class_="primary"), class_="actions-row"),
            el("section",
               el("h2", "Summary"),
               el("dl", el("dt", "App"), el("dd", f"{project.name} ({project.url})"), el("dt", "Run"), el("dd", f"{run.number}, {when(run.started_at)}"),
                  el("dt", "Screens"), el("dd", ", ".join(run.devices)), el("dt", "Test cases"), el("dd", str(len({r.case_id for r in self.studio.results(run.id)}))),
                  el("dt", "Results"), el("dd", f"{counts['passed']} passed, {counts['failed']} failed, {counts['skipped']} not run"),
                  el("dt", "Pass rate"), el("dd", f"{round(100 * counts['passed'] / ran) if ran else 0}%"),
                  el("dt", "Bugs"), el("dd", str(len(bugs))), class_="kv"),
               class_="panel"),
            el("section", el("h2", "Bugs"),
               el("table", el("thead", el("tr", el("th", "Bug"), el("th", "Severity"), el("th", "Title"), el("th", "Device"), el("th", "Actual result"))),
                  el("tbody", *[el("tr", el("td", b.code), el("td", b.severity), el("td", b.title), el("td", b.device), el("td", b.actual)) for b in bugs]))
               if bugs else el("p", "No bugs were found.", class_="faint"), class_="panel"),
            el("section", el("h2", "Failed test cases"),
               el("table", el("thead", el("tr", el("th", "ID"), el("th", "Test case"), el("th", "Device"), el("th", "Expected"), el("th", "Actual"))),
                  el("tbody", *[el("tr", el("td", cases[r.case_id].code), el("td", cases[r.case_id].title), el("td", r.device),
                                     el("td", cases[r.case_id].expected), el("td", r.actual)) for r in failed if r.case_id in cases]))
               if failed else el("p", "No test case failed.", class_="faint"), class_="panel"),
            el("p", "Made by QA Bot. Every result comes from a real browser run; the checks are decided by code.", class_="small"),
        ])
        title = f"Test report · {project.name} · run {run.number}"
        return self._page(title, body, csrf, "/", heading(title, back=(f"Run {run.number}", f"/run/{run.id}")))

    def _export(self, run_id: int) -> Answer:
        run = self.studio.run(run_id)
        project = self.studio.project(run.project_id)
        counts = self.studio.counts(run.id)
        cases = self.studio.cases(project.id)
        by_id = {c.id: c for c in cases}
        ran = counts["passed"] + counts["failed"]
        summary = xlsx.Sheet("Summary", ["", ""], [22, 70], key_value=True)
        for name, value in (("Project", project.name), ("App address", project.url), ("Run", run.number), ("Started", when(run.started_at)),
                            ("Ended", when(run.ended_at)), ("Screens", ", ".join(run.devices)), ("Passed", counts["passed"]),
                            ("Failed", counts["failed"]), ("Not run", counts["skipped"]),
                            ("Pass rate", f"{round(100 * counts['passed'] / ran) if ran else 0}%"),
                            ("Open bugs", len(self.studio.bugs(project.id, open_only=True)))):
            summary.add(name, value)
        sheet_cases = xlsx.Sheet("Test cases", ["ID", "Feature", "Test case", "Type", "Priority", "Steps", "Test data", "Expected result", "Sends a form", "On"],
                                 [8, 18, 40, 12, 10, 60, 40, 45, 12, 6], wrap=(5, 6, 7))
        for case in cases:
            steps = "\n".join(f"{n}. {describe(step)}" for n, step in enumerate(case.steps, start=1))
            sheet_cases.add(case.code, case.feature, case.title, KIND_WORDS.get(case.kind, case.kind), case.priority.capitalize(), steps,
                            case.test_data, case.expected, "Yes" if case.changes_data else "No", "Yes" if case.enabled else "No")
        sheet_run = xlsx.Sheet("Test run", ["ID", "Test case", "Device", "Result", "Actual result", "Seconds", "Bug"], [8, 40, 10, 10, 60, 9, 9],
                               results_column=3, wrap=(4,))
        for result in self.studio.results(run.id):
            case = by_id.get(result.case_id)
            if case is None:
                continue
            bug = self.studio.bug(result.bug_id).code if result.bug_id else ""
            sheet_run.add(case.code, case.title, result.device, {"skipped": "Not run"}.get(result.state, result.state.capitalize()),
                          result.actual, round(result.ms / 1000, 1), bug)
        sheet_bugs = xlsx.Sheet("Bugs", ["Bug", "Severity", "State", "Title", "Test case", "Device", "Expected", "Actual", "Found in run"],
                                [8, 10, 11, 45, 9, 10, 45, 50, 12], wrap=(6, 7))
        runs = {r.id: r.number for r in self.studio.runs(project.id, limit=1000)}
        for bug in self.studio.bugs(project.id):
            case = by_id.get(bug.case_id or 0)
            sheet_bugs.add(bug.code, bug.severity.capitalize(), STATE_WORDS.get(bug.state, bug.state), bug.title, case.code if case else "",
                           bug.device, bug.expected, bug.actual, runs.get(bug.first_run_id or 0, ""))
        data = xlsx.workbook([summary, sheet_cases, sheet_run, sheet_bugs])
        name = re.sub(r"[^A-Za-z0-9]+", "-", project.name).strip("-").lower() or "project"
        return Answer(200, data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                      {"Content-Disposition": f'attachment; filename="{name}-run{run.number}.xlsx"'})

    # ----------------------------------------------------------------- bugs

    def _bug_table(self, bugs: list[Bug], names: dict[int, str], *, with_project: bool = True, boxed: bool = True) -> Safe:
        rows = [el("tr", el("td", el("a", b.code, href=f"/bug/{b.id}"), class_="code"), el("td", pill(b.severity)),
                   el("td", el("a", b.title, href=f"/bug/{b.id}"), el("span", b.actual[:160], class_="sub")),
                   *([el("td", names.get(b.project_id, ""))] if with_project else []),
                   el("td", b.device, class_="hide-sm"), el("td", pill(b.state)), el("td", when(b.updated_at), class_="faint hide-sm")) for b in bugs]
        head = [el("th", "Bug"), el("th", "Severity"), el("th", "Title"), *([el("th", "App")] if with_project else []), el("th", "Screen", class_="hide-sm"),
                el("th", "State"), el("th", "Changed", class_="hide-sm")]
        table = el("table", el("thead", el("tr", *head)), el("tbody", *rows))
        return el("div", table, class_="table-box") if boxed else el("div", table, class_="scroll-x")

    def _bugs(self, csrf: str, show: str) -> Answer:
        names = {p.id: p.name for p in self.studio.projects()}
        every = self.studio.bugs()
        picked = [b for b in every if (b.state != "closed" if show == "open" else b.state == "closed" if show == "closed" else True)]
        tabs = el("nav", *[el("a", f"{label} ({n})", href=f"/bugs?show={key}", class_="on" if show == key else "")
                           for key, label, n in (("open", "Open", sum(b.state != "closed" for b in every)),
                                                 ("closed", "Closed", sum(b.state == "closed" for b in every)), ("all", "All", len(every)))],
                  class_="sub")
        body = join([tabs, self._bug_table(picked, names) if picked else el("div", el("p", "No bugs here.", class_="faint"), class_="panel empty")])
        return self._page("Bugs", body, csrf, "/bugs", heading("Bugs", sub="Every bug that a run found. A bug closes itself when its test passes again."))

    def _bug(self, bug_id: int, csrf: str, done: str) -> Answer:
        bug = self.studio.bug(bug_id)
        project = self.studio.project(bug.project_id)
        case = self.studio.case(bug.case_id) if bug.case_id else None
        result = self.studio.bug_result(bug.id, bug.device)
        seen = self.studio.bug_devices(bug.id)
        change = hubpages.form(f"/bug/{bug.id}/state", csrf,
                               el("select", *[el("option", STATE_WORDS[s], value=s, selected=s == bug.state) for s in BUG_STATES], name="state",
                                  aria_label="State"),
                               el("button", "Change", type="submit", class_="soft"), class_="row")
        start = [f"Start {project.url.removeprefix('app:')} in a fresh {TEMPLATES[project.kind].title} test machine"] if project.kind != "web" else []
        repro = el("ol", *[el("li", text) for text in start + [describe(step) for step in case.steps]], class_="repro") if case else el("p", "-")
        facts = el("dl",
                   el("dt", "App"), el("dd", el("a", project.name, href=f"/p/{project.id}")),
                   el("dt", "Test case"), el("dd", f"{case.code} · {case.title}" if case else "-"),
                   el("dt", "Seen on"), el("dd", ", ".join(seen) or bug.device),
                   el("dt", "Test data"), el("dd", case.test_data if case and case.test_data else "-"),
                   el("dt", "Found"), el("dd", when(bug.created_at)),
                   el("dt", "Last seen"), el("dd", when(bug.updated_at)),
                   class_="kv")
        body = join([
            el("p", done[:200], class_="note") if done else Safe(""),
            el("div", el("div", el("b", "Expected"), bug.expected), el("div", el("b", "Actual"), bug.actual, class_="bad"), class_="ea"),
            el("div",
               el("section", el("div", el("h2", el("span", icon("list"), class_="icon-tile"), "Steps to reproduce"), class_="card-head"), repro,
                  el("h3", f"Pictures of the run, on {result.device}") if result else Safe(""), self._steps(result) if result else Safe(""), class_="panel"),
               el("div", el("section", el("div", el("h2", "Details"), class_="card-head"), facts, el("h3", "State"), change, class_="panel"),
                  self._evidence(result.evidence) if result else Safe("")),
               class_="grid-2"),
        ])
        title = f"{bug.code} · {bug.title}"
        return self._page(title, body, csrf, "/bugs", heading(title, back=("Bugs", "/bugs"), tile="bug",
                                                              sub=join([pill(bug.severity, f"{bug.severity.capitalize()} severity"), " ", pill(bug.state)])))

    # ------------------------------------------------------------- machines

    def machine(self) -> dict[str, Any]:
        if self._machine is not None:
            return self._machine()
        memory = memory_gb()
        disk = shutil.disk_usage(self.folder) if self.folder.exists() else None
        return {"browser": find_browser() or "", "memory": memory, "disk_free_gb": disk.free / 1024**3 if disk else None,
                "cpus": os.cpu_count() or 0, "models": model_server(self.model_url), "adb": shutil.which("adb") or "",
                "docker": shutil.which("docker") or "", "lab": self.lab.check() if self.lab is not None else None}

    def _machines(self, csrf: str) -> Answer:
        m = self.machine()
        memory = m["memory"]
        models = m["models"]
        model_state = ("off", "Not set") if not self.model else \
            ("failed", "No answer") if models is None else \
            ("ready", "Ready") if self.model in models else ("failed", "Not on the server")
        cards = [
            ("This computer", "cpu", "ready", "Ready", f"{m['cpus']} CPU cores" + (f" · {memory[0]:.1f} GB memory ({memory[1]:.1f} GB free)" if memory else "")
             + (f" · {m['disk_free_gb']:.0f} GB free disk" if m["disk_free_gb"] is not None else "")),
            ("Web browser", "globe", "ready" if m["browser"] else "failed", "Ready" if m["browser"] else "Missing",
             (m["browser"] + " · tests at desktop, tablet and phone size") if m["browser"] else "No Edge, Chrome or Chromium was found."),
            ("AI model", "sparkle", model_state[0], model_state[1], f"{self.model or 'none'}" + (f" · on the server: {', '.join(models)}" if models else "")
             + ". The fixed QA rules work without a model."),
            ("Worker", "box", "running" if self.worker.busy else "ready", "Busy" if self.worker.busy else "Idle",
             f"Now: {self.worker.busy}" if self.worker.busy else f"{self.worker.waiting()} job(s) waiting. One job runs at a time, so a small server is not filled up."),
            ("Android apps", "phone", "off", "Not on this machine",
             "Not built yet. It needs Android in Docker (redroid), which needs the binder module of a Linux kernel"
             + (": this Docker has it." if (m.get("lab") or {}).get("binder") else
                ": this Docker does not have it." if (m.get("lab") or {}).get("binder") is False else ".")),
            *self._lab_cards(m.get("lab"), m["docker"]),
        ]
        grid = el("div", *[el("section", el("div", el("span", icon(ic), class_="icon-tile" + ("" if state in ("ready", "running") else " off")),
                                               pill(state, label), class_="row"),
                                  el("h2", name), el("p", text), class_="panel machine" + (" off" if state == "off" else ""))
                             for name, ic, state, label, text in cards], class_="machines")
        note = el("p", "A 7B model needs about 5 GB of memory, a 3B model about 2.5 GB. On a server with 12 GB that also runs other "
                       "things, use a 3B model (for example qwen2.5:3b).", class_="small")
        return self._page("Machines", join([grid, note]), csrf, "/machines",
                          heading("Machines", sub="What this computer can test now. Every value is read from this machine.", tile="lab"))

    @staticmethod
    def _lab_cards(lab: dict[str, Any] | None, docker: str) -> list[tuple[str, str, str, str, str]]:
        if not lab or not lab.get("server"):
            why = (lab or {}).get("why") or "Docker runs the test machines of desktop apps."
            return [("Desktop apps", "window", "off", "Needs Docker", "Linux programs, and Windows programs in Wine, each in a fresh test machine."),
                    ("Docker", "box", "off" if not docker else "failed", "Not found" if not docker else "Not running", why)]
        server, images = lab["server"], lab.get("images") or {}
        built = [TEMPLATES[name].title for name, ok in images.items() if ok]
        missing = [TEMPLATES[name].title for name, ok in images.items() if not ok]
        machines = ("Built: " + ", ".join(built) + ". " if built else "") + \
            ("Built on first use: " + ", ".join(missing) + "." if missing else "")
        facts = f"Docker {server.get('version', '')} · {server.get('os', '')}/{server.get('arch', '')}" + \
            (f" · kernel {server['kernel']}" if server.get("kernel") else "") + \
            (f" · {server['cpus']} CPUs, {server['memory_gb']} GB for Docker" if server.get("cpus") else "")
        return [("Desktop apps", "window", "ready", "Ready", "Linux programs, and Windows programs in Wine. " + machines),
                ("Docker", "box", "ready", "Running", facts)]

    # ------------------------------------------------------------------ api

    def _feed(self, project_id: int, after: int) -> Answer:
        project = self.studio.project(project_id)
        events = self.studio.events(project_id=project.id, after=after)
        return as_json({"state": project.state, "note": project.note,
                        "events": [{"id": e.id, "at": e.at, "kind": e.kind, "text": e.text} for e in events]})

    def _live(self, run_id: int, after: int) -> Answer:
        run = self.studio.run(run_id)
        counts = self.studio.counts(run.id)
        counts["done"] = counts["passed"] + counts["failed"] + counts["skipped"] + counts["blocked"]
        events = self.studio.events(run_id=run.id, after=after)
        now, step, picture, device = "", "", "", run.devices[0] if run.devices else "desktop"
        running = [r for r in self.studio.results(run.id) if r.state == "running"]
        if running:
            result = running[-1]
            case = self.studio.case(result.case_id)
            now = f"{case.code} on {result.device}: {case.title}"
            device = result.device
            steps = self.studio.steps(result.id)
            if steps:
                step = f"Step {steps[-1].n}: {steps[-1].text}"
                picture = f"/shot/{steps[-1].picture}" if steps[-1].picture else ""
        if not picture:
            last = self.studio.last_picture(run.id)
            picture = f"/shot/{last}" if last else ""
        return as_json({"state": run.state, "counts": counts, "now": now, "step": step, "picture": picture, "device": device,
                        "events": [{"id": e.id, "at": e.at, "kind": e.kind, "text": e.text} for e in events]})

    def _shot(self, run_id: int, name: str) -> Answer:
        path = self.folder / "shots" / str(run_id) / name
        if not path.is_file():
            return Answer(404, b"", "text/plain; charset=utf-8")
        return Answer(200, path.read_bytes(), "image/jpeg", {"Cache-Control": "private, max-age=86400"})


def _number(text: str) -> int:
    return int(text) if text.isdigit() and len(text) < 12 else 0
