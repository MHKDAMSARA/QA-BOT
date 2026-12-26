"""The web hub: the AI QA engineer, the website audit and the code checks, in a browser.

The AI QA engineer (qa.studio.web) has the home page: projects, test cases, runs, bugs.
The code checks (PLAN.md, section 7, Phase 4) keep their pages: Overview, Runs, Review, Ask, Status.

Safety rules of the hub:

* It listens on this machine only (127.0.0.1). It has no public port. To
  reach it from a phone, use your private network (for example
  "tailscale serve"), and tell the hub its name there with ``--name``.
* Without a login nothing is shown. A request that changes something
  must come from a page of the hub and carry the secret value of its
  session.
* Every text from tests, scanners, the API and the model is shown as
  plain text (see qa.hubpages). The pages of the code checks have no
  script. The pages of the AI QA engineer load one script file of the
  tool and nothing else (their answers carry their own policy).
* The hub shows the scope file. It cannot change it.
* The hub can start one thing: the button "Run all checks now" puts a run
  of a registered project into the queue and lets the worker run it.
  It runs what qa.toml of that project says, nothing that a request
  names. Besides that it reads the store, stores your review decisions,
  asks the fixed questions, and turns the stop switch.
"""

from __future__ import annotations

import base64
import os
import re
import secrets
import signal
import sqlite3
import sys
import threading
import time
from datetime import UTC, datetime
from collections.abc import Callable
from dataclasses import dataclass, field
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from qa import backup as backups
from qa import chat, hubintro, hubpages, recipes, review, runqueue, upload
from qa import scope as scopes
from qa.checkout import CheckoutError, commit_id
from qa.config import ConfigError, load_config
from qa.fixes import fix_for
from qa.doctor import collect, render_text
from qa.hubauth import (
    COOKIE,
    DEVICE_COOKIE,
    DEVICE_SECONDS,
    SESSION_SECONDS,
    Devices,
    HubAuthError,
    LoginGuard,
    Session,
    Sessions,
    TokenCheck,
    allowed_hosts,
    allowed_origins,
    same,
)
from qa.hubpages import Safe
from qa.index import index_file
from qa.lab.machines import Lab
from qa.llm import LlmClient, LlmError
from qa.models import FindingKind, JobStatus, LlmConfig, ProofLevel, QaConfig, ReviewChoice
from qa.paths import QaPaths
from qa.publiccheck import PublicChecker, PublicError, PublicReport
from qa.report import render_markdown
from qa.safe_text import one_line
from qa.store import Store, StoreError
from qa.studio import ai as studio_ai
from qa.studio import assets as studio_assets
from qa.studio.db import Studio
from qa.studio.schedule import Scheduler
from qa.studio.web import Answer, StudioWeb
from qa.studio.worker import Worker

DEFAULT_PORT = 8765
MAX_BODY_BYTES = 64 * 1024  # a bigger form is refused
MAX_DRAIN_BYTES = 1024 * 1024  # a body up to this size is read before it is refused
MAX_FIELDS = 30
MAX_UPLOAD_BYTES = 400 * 1024 * 1024  # the app file of a desktop test
UPLOAD_PATHS = ("/test/new",)  # the only pages that take a file
RUNS_SHOWN = 10
REVIEW_SHOWN = 20
MACHINE_CACHE_S = 300.0
FAILED_LOGIN_PAUSE_S = 1.0
HEADERS = {
    # No script at all, no frame, no form to another site, nothing from another site.
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; img-src 'self'; manifest-src 'self'; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}
_STATIC = {
    "/static/hub.css": ("text/css; charset=utf-8", hubpages.CSS),
    "/static/manifest.webmanifest": ("application/manifest+json", hubpages.MANIFEST),
    "/static/icon.svg": ("image/svg+xml", hubpages.ICON),
    "/static/app.js": ("text/javascript; charset=utf-8", studio_assets.APP_JS),
    "/static/login.js": ("text/javascript; charset=utf-8", hubintro.LOGIN_JS),
}


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]  # names in small letters
    form: dict[str, str] = field(default_factory=dict)
    client: str = ""  # the address of the visitor, for the limits of the visitor check


@dataclass
class Response:
    status: int = 200
    body: bytes = b""
    content_type: str = "text/html; charset=utf-8"
    headers: dict[str, str] = field(default_factory=dict)
    cookies: list[str] = field(default_factory=list)  # more Set-Cookie lines


def _file(request: Request) -> Response:
    """A file of the login page (the video). A part of it when the browser asks for one (Safari does)."""
    data = hubintro.file_bytes(request.path)
    kind = hubintro.FILES[request.path]
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "max-age=86400"}
    wanted = re.fullmatch(r"bytes=(\d*)-(\d*)", request.headers.get("range", "").strip())
    if wanted is None or not (wanted[1] or wanted[2]):
        return Response(200, data, kind, headers)
    size = len(data)
    if wanted[1]:
        start, end = int(wanted[1]), min(int(wanted[2]) if wanted[2] else size - 1, size - 1)
    else:
        start, end = max(0, size - int(wanted[2])), size - 1
    if start >= size or start > end:
        return Response(416, b"", kind, {**headers, "Content-Range": f"bytes */{size}"})
    return Response(206, data[start:end + 1], kind, {**headers, "Content-Range": f"bytes {start}-{end}/{size}"})


def _redirect(path: str, **query: str) -> Response:
    return Response(303, headers={"Location": path + ("?" + urlencode(query) if query else "")})


def _from_answer(answer: Answer) -> Response:
    return Response(answer.status, answer.body, answer.content_type, answer.headers)


def _plain(status: int, message: str) -> Response:
    return Response(status, (message + "\n").encode("utf-8"), "text/plain; charset=utf-8")


class Hub:
    """Answers the requests. One object for the whole life of the server."""

    def __init__(
        self,
        paths: QaPaths,
        port: int = DEFAULT_PORT,
        names: list[str] | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        start_worker: Callable[[], None] | None = None,
        public: bool = False,
        trust_proxy: bool = False,
        model: str = "",
        checker: PublicChecker | None = None,
    ) -> None:
        self.paths = paths
        # public: a visitor without a login may use the check of a website (and only that).
        self.public = public
        self.trust_proxy = trust_proxy  # the hub runs behind a web server on this machine
        self.checker = checker or PublicChecker(paths.home / "public", model=model, llm_log=paths.llm_log)
        self._start_worker = start_worker if start_worker is not None else self._worker_thread
        self._working = threading.Event()
        self.port = port
        self.names = [name.strip().lower() for name in (names or []) if name.strip()]
        self.hosts = allowed_hosts(port, self.names)
        self.origins = allowed_origins(port, self.names)
        self.tokens = TokenCheck(paths.home)
        self.devices = Devices(paths.home)
        self.sessions = Sessions(clock)
        self.guard = LoginGuard(clock)
        self._sleep = sleep
        self._clock = clock
        self._machine: tuple[float, str] | None = None
        self._door = ""  # the key of the program window, see open_door()
        self._door_lock = threading.Lock()
        # The AI QA engineer: its data, its background worker (one job at a time) and its pages.
        folder = paths.home / "studio"
        self.studio = Studio(folder / "studio.sqlite")
        self.studio.end_unfinished()
        self.lab = Lab()
        self.uploads = folder / "uploads"
        for left in self.uploads.glob("upload-*.part"):  # an upload that a stop of the hub cut off
            left.unlink(missing_ok=True)
        planner = None
        if model:
            config = LlmConfig(enabled=True, model=model, context_tokens=4096, prompt_tokens=1500, max_output_tokens=studio_ai.MAX_OUTPUT_TOKENS, timeout_s=900)
            planner = studio_ai.make_planner(LlmClient(config, paths.llm_log))
        self.studio_worker = Worker(self.studio, folder, ai_planner=planner, lab=self.lab)
        self.studio_worker.link = f"http://127.0.0.1:{port}"
        self.schedule = Scheduler(self.studio_worker)  # it starts when the hub serves pages, see serve()
        self.studio_web = StudioWeb(self.studio, self.studio_worker, folder, model=model, lab=self.lab, uploads=self.uploads,
                                    auditor=self.checker)

    # ------------------------------------------------------------ requests

    def may_upload(self, path: str, headers: dict[str, str]) -> bool:
        """A file may be sent only to a page that takes one, from a page of the hub, by a device that is logged in.

        This is checked before the body is read, so nobody else can fill the disk.
        """
        if path not in UPLOAD_PATHS or headers.get("host", "").lower() not in self.hosts:
            return False
        request = Request("POST", path, {}, headers)
        try:
            _session_id, session = self._session(request)
        except HubAuthError:
            return False
        return session is not None and self._from_own_page(request)

    def respond(self, request: Request) -> Response:
        """The answer to one request. Every check is here, in this order."""
        if request.headers.get("host", "").lower() not in self.hosts:
            return _plain(421, "This address is not served.")
        if request.method not in ("GET", "HEAD", "POST"):
            return _plain(405, "This method is not allowed.")
        if request.path in _STATIC and request.method != "POST":
            kind, content = _STATIC[request.path]
            return Response(200, content.encode("utf-8"), kind, {"Cache-Control": "no-cache"})
        if request.path in hubintro.FILES and request.method != "POST":
            return _file(request)
        try:
            session_id, session = self._session(request)
        except HubAuthError as err:
            return _plain(500, str(err))
        if request.method == "POST" and not self._from_own_page(request):
            return _plain(403, "This request did not come from a page of the hub.")
        visitor = self._visitor(request, session)
        if visitor is not None:
            return visitor
        if request.path == "/login/app":
            return self._enter(request)
        if request.path in ("/login", "/login/hold"):
            return self._login(request, session)
        if session is None:
            # Without a login nothing is shown, and nothing is done.
            return _redirect("/login") if request.method != "POST" else _plain(403, "Log in first.")
        if request.method == "POST":
            if not same(request.form.get("csrf", ""), session.csrf):
                return _plain(403, "This form is too old. Open the page again.")
            answer = self.studio_web.post(request.path, request.form, session.csrf)
            if answer is not None:
                return _from_answer(answer)
            return self._post(request, session, session_id)
        answer = self.studio_web.get(request.path, request.query, session.csrf)
        if answer is not None:
            return _from_answer(answer)
        return self._get(request, session)

    # ------------------------------------------------------ website check

    def _any_page(self, title: str, body: Safe, session: Session | None, status: int = 200, refresh: int = 0) -> Response:
        """A page in the frame of a logged-in device, or in the frame for a visitor."""
        if session is not None:
            stopped = runqueue.is_stopped(self.paths)
            page = hubpages.page(title, body, csrf=session.csrf, active="/new", stopped=stopped, refresh=refresh,
                                 nav=self.studio_web.sidebar(None, "/new"))
        else:
            page = hubpages.page(title, body, wide=True, refresh=refresh, visitor_links=self.public)
        return Response(status, page)

    def _visitor(self, request: Request, session: Session | None) -> Response | None:
        """The pages of the website check. None: the request is for another page."""
        path, method = request.path, request.method
        csrf = session.csrf if session is not None else ""
        if method != "POST" and ((path == "/" and self.public) or (path == "/new" and session is not None)):
            return self._any_page("Check a website", hubpages.landing_page(csrf=csrf), session)
        if path == "/check" and method == "POST":
            # Your own check (a logged-in device with the secret of its session) may also take
            # an address on this machine. A visitor gets the strict check.
            own = session is not None and same(request.form.get("csrf", ""), session.csrf)
            if not own and not self.public:
                return _plain(403, "Log in first.")
            devices = [name for name in ("desktop", "tablet", "phone") if request.form.get(f"device-{name}") == "on"]
            try:
                report_id = self.checker.start(
                    request.form.get("url", ""),
                    devices,
                    request.form.get("purpose", ""),
                    request.form.get("words", ""),
                    request.client or "unknown",
                    strict=not own,
                )
            except PublicError as err:
                return self._any_page("Check a website", hubpages.landing_page(str(err), csrf if own else ""), session, 400)
            return _redirect(f"/r/{report_id}")
        if path.startswith("/r/") and method != "POST":
            if session is None and not self.public:
                return _redirect("/login")
            return self._report(path, session)
        return None

    def _report(self, path: str, session: Session | None) -> Response:
        parts = path.split("/")
        report = self.checker.get(parts[2]) if len(parts) in (3, 4) else None
        if report is None:
            return self._any_page("Not found", hubpages.note("There is no such report, or it is older than a day.", "warn"), session, 404)
        if len(parts) == 4:
            if parts[3] == "report.html" and report.state in ("done", "failed"):
                return self._download(report)
            device = parts[3].removesuffix(".png")
            image = self.checker.picture(report.id, device) if parts[3].endswith(".png") else None
            if image is None:
                return _plain(404, "There is no such picture.")
            return Response(200, image, "image/png")
        if report.state in ("waiting", "working"):
            return self._any_page("Checking", hubpages.waiting_page(report.state, report.url), session, refresh=3)
        return self._any_page("Audit report", self._report_body(report), session)

    @staticmethod
    def _report_body(report: PublicReport) -> Safe:
        issues = []
        for number, finding in enumerate(report.findings, 1):
            fix = fix_for(finding)
            issues.append(
                hubpages.IssueView(
                    number=number,
                    severity=finding.severity.value,
                    title=fix.title if fix is not None else finding.rule_id,
                    message=finding.message,
                    evidence=finding.snippet or "",
                    why=fix.why if fix is not None else "",
                    how=fix.how if fix is not None else "",
                )
            )
        made = datetime.fromtimestamp(report.made_at, tz=UTC).strftime("%Y-%m-%d %H:%M UTC")
        return hubpages.report_page(
            report.id, report.url, made, report.seconds, report.pages, issues, report.pictures,
            report.checklist, report.summary, report.summary_by, report.notes, report.error,
        )  # fmt: skip

    def _download(self, report: PublicReport) -> Response:
        """The report as one HTML file, with its style and its pictures inside."""
        html = hubpages.page("Audit report", self._report_body(report), wide=True).decode("utf-8")
        html = re.sub(r'<link rel="stylesheet"[^>]*>', lambda _m: f"<style>{hubpages.CSS}</style>", html, count=1)
        for device in report.pictures:
            image = self.checker.picture(report.id, device)
            if image is not None:
                data = "data:image/png;base64," + base64.b64encode(image).decode("ascii")
                html = html.replace(f'src="/r/{report.id}/{device}.png"', f'src="{data}"')
        headers = {"Content-Disposition": 'attachment; filename="qa-audit-report.html"'}
        return Response(200, html.encode("utf-8"), headers=headers)

    def _session(self, request: Request) -> tuple[str, Session | None]:
        cookie: SimpleCookie = SimpleCookie()
        try:
            cookie.load(request.headers.get("cookie", ""))
        except CookieError:
            return "", None
        session_id = cookie[COOKIE].value if COOKIE in cookie else ""
        return session_id, self.sessions.find(session_id, self.tokens.generation())

    def _from_own_page(self, request: Request) -> bool:
        origin = request.headers.get("origin", "")
        if origin:
            return origin.lower() in self.origins
        referer = request.headers.get("referer", "").lower()
        return any(referer.startswith(own + "/") for own in self.origins)

    def _cookie(self, request: Request, session_id: str, max_age: int) -> str:
        secure = "; Secure" if request.headers.get("host", "").lower().split(":")[0] in self.names else ""
        return f"{COOKIE}={session_id}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}{secure}"

    # --------------------------------------------------------------- login

    def _local(self, request: Request) -> bool:
        """A browser on the machine of the hub itself: it may come in by holding Space.

        Not when the hub runs behind a web server or for visitors (public): then every
        request comes through the web server, and the address alone proves nothing.
        """
        return not self.trust_proxy and not self.public and request.client in ("127.0.0.1", "::1")

    def _device(self, request: Request) -> str:
        cookie: SimpleCookie = SimpleCookie()
        try:
            cookie.load(request.headers.get("cookie", ""))
        except CookieError:
            return ""
        return cookie[DEVICE_COOKIE].value if DEVICE_COOKIE in cookie else ""

    def _may_hold(self, request: Request, generation: str) -> tuple[bool, str]:
        if self._local(request):
            return True, "This is the computer of the hub, so no token is needed here."
        if self.devices.known(self._device(request), generation):
            return True, "This device is remembered: the token was typed on it once."
        return False, ("Type the login token once on this device. With \"Remember this device\", "
                       "it comes in by holding Space from then on.")

    def _intro(self, request: Request, generation: str, message: str = "", status: int = 200) -> Response:
        may_hold, why = self._may_hold(request, generation)
        page = hubintro.intro_page(may_hold=may_hold, why=why, message=message)
        return Response(status, page, headers={"Content-Security-Policy": hubintro.LOGIN_CSP})

    def open_door(self) -> str:
        """The address that logs the window of the program in (qa.desktop_app). It works once, and only here."""
        with self._door_lock:
            self._door = secrets.token_urlsafe(32)
            return "/login/app?" + urlencode({"key": self._door})

    def _enter(self, request: Request) -> Response:
        with self._door_lock:
            good = bool(self._door) and self._local(request) and request.method == "GET" and same(request.query.get("key", ""), self._door)
            if good:
                self._door = ""
        if not good:
            return _redirect("/login")
        try:
            session_id, _new = self.sessions.start(self.tokens.generation())
        except HubAuthError as err:
            return _plain(500, str(err))
        response = _redirect("/")
        response.headers["Set-Cookie"] = self._cookie(request, session_id, SESSION_SECONDS)
        return response

    def _login(self, request: Request, session: Session | None) -> Response:
        try:
            generation = self.tokens.generation()
        except HubAuthError as err:
            return _plain(500, str(err))
        if request.method != "POST":
            if session is not None or request.path != "/login":
                return _redirect("/")
            return self._intro(request, generation)
        if session is not None:
            return _redirect("/")
        if self.guard.closed():
            return self._intro(request, generation, "Too many wrong tries. Wait five minutes.", 429)
        remember = ""
        if request.path == "/login/hold":
            if not self._may_hold(request, generation)[0]:
                self.guard.failed()
                self._sleep(FAILED_LOGIN_PAUSE_S)
                return self._intro(request, generation, "This device is not known yet.", 403)
        else:
            try:
                good = self.tokens.matches(request.form.get("token", ""))
            except HubAuthError as err:
                return _plain(500, str(err))
            if not good:
                self.guard.failed()
                self._sleep(FAILED_LOGIN_PAUSE_S)
                return self._intro(request, generation, "This token is not right.", 403)
            if request.form.get("remember") == "1":
                try:
                    remember = self.devices.remember(generation)
                except HubAuthError as err:
                    return _plain(500, str(err))
        session_id, _new = self.sessions.start(generation)
        response = _redirect("/")
        response.headers["Set-Cookie"] = self._cookie(request, session_id, SESSION_SECONDS)
        if remember:
            # Sent back only to the login pages, never to the other pages of the hub.
            secure = "; Secure" if "Secure" in self._cookie(request, "", 0) else ""
            response.cookies.append(f"{DEVICE_COOKIE}={remember}; Path=/login; HttpOnly; SameSite=Strict; Max-Age={DEVICE_SECONDS}{secure}")
        return response

    # --------------------------------------------------------------- pages

    def _page(
        self, title: str, body: Safe, session: Session | None = None, active: str = "", status: int = 200
    ) -> Response:
        stopped = session is not None and runqueue.is_stopped(self.paths)
        csrf = session.csrf if session is not None else ""
        nav = self.studio_web.sidebar(None, active) if session is not None else None
        return Response(status, hubpages.page(title, body, csrf=csrf, active=active, stopped=stopped, nav=nav))

    def _projects(self) -> list[tuple[str, Path, QaConfig | None]]:
        """(name, folder, config) of every registered project. The config is None when it cannot be read."""
        found: list[tuple[str, Path, QaConfig | None]] = []
        try:
            folders = runqueue.registered(self.paths)
        except runqueue.QueueError:
            return []
        for folder in folders:
            try:
                config = load_config(folder)
                found.append((config.project.name, folder, config))
            except ConfigError:
                found.append((folder.name, folder, None))
        return found

    def _pick(self, wanted: str) -> tuple[str, Path, QaConfig] | None:
        """The project with this name, or the first one."""
        usable = [(name, folder, config) for name, folder, config in self._projects() if config is not None]
        for item in usable:
            if item[0] == wanted:
                return item
        return usable[0] if usable and not wanted else None

    def _get(self, request: Request, session: Session) -> Response:
        path = request.path
        if path == "/":
            return _redirect("/dashboard")
        if path == "/dashboard":
            body = self._dashboard(session.csrf, one_line(request.query.get("done", ""), 300))
            return self._page("Code checks", body, session, "/dashboard")
        if path == "/runs":
            return self._page("Runs", self._runs(), session, "/runs")
        if path.startswith("/runs/") and path[6:].isdigit() and len(path) < 20:
            return self._run(int(path[6:]), session)
        if path == "/review":
            return self._review(request.query.get("project", ""), session, request.query.get("done", ""))
        if path == "/ask":
            return self._ask_form(request.query.get("project", ""), session)
        if path == "/status":
            return self._status(session, request.query.get("done", ""))
        return self._page("Not found", hubpages.note("There is no such page.", "warn"), session, status=404)

    def _post(self, request: Request, session: Session, session_id: str) -> Response:
        path = request.path
        if path == "/logout":
            self.sessions.end(session_id)
            response = _redirect("/login")
            response.headers["Set-Cookie"] = self._cookie(request, "", 0)
            return response
        if path == "/review/decide":
            return self._decide(request.form)
        if path == "/run":
            return self._run_now(request.form)
        if path == "/ask":
            return self._ask(request.form, session)
        if path in ("/status/stop", "/status/resume"):
            try:
                runqueue.set_stopped(self.paths, path == "/status/stop")
            except runqueue.QueueError as err:
                return _redirect("/status", done=str(err))
            return _redirect("/status", done="Runs are stopped." if path == "/status/stop" else "Runs are on again.")
        return _plain(404, "There is no such action.")

    # ----------------------------------------------------------- dashboard

    def _worker_thread(self) -> None:
        """Run what waits in the queue, in the background. Only one such thread works at a time."""
        if self._working.is_set():
            return

        def work() -> None:
            try:
                for _ in range(120):  # another worker can be busy: wait for it, at most ten minutes
                    if not runqueue.work_once(self.paths).busy:
                        break
                    time.sleep(5)
            except Exception as exc:  # noqa: BLE001 - a broken run must not stop the hub
                print(f"qa hub: the worker failed ({type(exc).__name__})", file=sys.stderr)
            finally:
                self._working.clear()

        self._working.set()
        threading.Thread(target=work, daemon=True).start()

    def _run_now(self, form: dict[str, str]) -> Response:
        """The button "Run all checks now": put a run of the newest commit into the queue."""
        picked = self._pick(form.get("project", ""))
        if picked is None or not form.get("project"):
            return _plain(400, "This project is not known.")
        name, folder, _config = picked
        if runqueue.is_stopped(self.paths):
            return _redirect("/dashboard", done="Runs are stopped. Turn them on again on the Status page.")
        try:
            added = runqueue.add_run(self.paths, folder, commit_id(folder, "HEAD"))
        except (runqueue.QueueError, CheckoutError, StoreError, sqlite3.Error) as err:
            return _redirect("/dashboard", done=str(err))
        self._start_worker()
        text = f"A run of {name} was started." if added else f"A run of {name} already waits."
        return _redirect("/dashboard", done=text + " Open this page again in a minute.")

    @staticmethod
    def _checks(config: QaConfig) -> list[tuple[str, bool, str]]:
        """What qa.toml turns on for a project, for the dashboard."""
        return [
            ("Tests", True, "your own tests, with coverage and a second try for a failing test"),
            ("Code scanners", bool(config.scanners.enabled), "security scanners for code, dependencies and secrets"),
            ("API", config.api.enabled, "requests to a test copy of your API"),
            ("Website", config.web.enabled, "pages, links, safety headers and cookies of your site"),
            ("Code audit", config.code.enabled, "unsafe lines in Python code: eval, shell, passwords in the code"),
            ("Gaps in the tests", config.mutation.enabled, "small changes that a test must notice"),
            ("Local model", config.llm.enabled, "summaries and ideas, on this machine only"),
            ("Android app", False, "not built yet: it needs an Android emulator on this machine"),
        ]

    def _dashboard(self, csrf: str = "", message: str = "") -> Safe:
        """One card per project, with the numbers of its newest run. Every number comes from the store."""
        cards: list[hubpages.ProjectCard] = []
        listed = self._projects()
        has_store = self.paths.store.is_file()
        try:
            for name, _folder, config in listed:
                if config is None:
                    cards.append(hubpages.ProjectCard(name, problem="The qa.toml of this project cannot be read."))
                    continue
                if not has_store:
                    cards.append(hubpages.ProjectCard(name, problem="No run yet."))
                    continue
                with Store.open(self.paths.store) as store:
                    run = store.last_run(name)
                    if run is None:
                        cards.append(hubpages.ProjectCard(name, problem="No finished run yet."))
                        continue
                    report = store.build_report(run.id)
                    seen = store.findings_for_run(run.id)
                    waiting = review.build_list(store, name, 1).open_total
                    green = store.is_green(run.id)
                counts = report.counts
                coverage = "not measured"
                if counts.lines_valid > 0:
                    coverage = f"{counts.lines_covered * 100 // counts.lines_valid}%"
                proven = (ProofLevel.REPRODUCED, ProofLevel.CONFIRMED)
                cards.append(
                    hubpages.ProjectCard(
                        name,
                        run_id=run.id,
                        started=run.started_at,
                        commit=run.commit_sha[:10],
                        green=green,
                        tests_passed=counts.tests_passed,
                        tests_total=counts.tests_total,
                        tests_failed=counts.tests_failed + counts.tests_error,
                        coverage=coverage,
                        new=counts.findings_new,
                        waiting=waiting,
                        bugs=sum(1 for f in seen if f.kind is not FindingKind.MUTANT and f.proof_level in proven),
                        gaps=sum(1 for f in seen if f.kind is FindingKind.MUTANT),
                        not_tested=len(report.not_tested),
                        kinds=sorted((kind.replace("_", " "), number) for kind, number in counts.by_kind.items()),
                        checks=self._checks(config),
                    )
                )
        except (StoreError, sqlite3.Error, review.ReviewError):
            return hubpages.note("The store cannot be read.", "warn")
        return hubpages.dashboard_page(cards, runqueue.is_stopped(self.paths), csrf, self._working.is_set(), message)

    # ---------------------------------------------------------------- runs

    def _runs(self) -> Safe:
        projects: list[hubpages.ProjectRuns] = []
        listed = self._projects()
        if not listed or not self.paths.store.is_file():
            return hubpages.runs_page([hubpages.ProjectRuns(name, problem="No run yet.") for name, _f, _c in listed])
        try:
            with Store.open(self.paths.store) as store:
                for name, _folder, config in listed:
                    if config is None:
                        projects.append(hubpages.ProjectRuns(name, problem="The qa.toml of this project cannot be read."))
                        continue
                    rows = []
                    for run in store.runs_of_project(name, RUNS_SHOWN):
                        counts = store.build_report(run.id).counts
                        tests = f"{counts.tests_passed} of {counts.tests_total} passed"
                        rows.append(
                            hubpages.RunRow(
                                run.id, run.started_at, run.commit_sha[:10], run.status.value, tests, counts.findings_new, run.trigger
                            )
                        )
                    projects.append(hubpages.ProjectRuns(name, rows))
        except (StoreError, sqlite3.Error):
            return hubpages.note("The store cannot be read.", "warn")
        return hubpages.runs_page(projects)

    def _run(self, run_id: int, session: Session) -> Response:
        names = {name for name, _folder, config in self._projects() if config is not None}
        report = None
        if self.paths.store.is_file():  # opening a store that is not there would make an empty one
            try:
                with Store.open(self.paths.store) as store:
                    report = store.build_report(run_id)
            except (KeyError, StoreError, sqlite3.Error):
                report = None
        # Only runs of registered projects are shown.
        if report is None or report.run.project not in names:
            return self._page("Not found", hubpages.note("There is no such run.", "warn"), session, status=404)
        return self._page(f"Run {run_id}", hubpages.run_page(render_markdown(report)), session, "/runs")

    # -------------------------------------------------------------- review

    def _review(self, wanted: str, session: Session, message: str = "", problem: str = "") -> Response:
        picked = self._pick(wanted)
        names = [name for name, _folder, config in self._projects() if config is not None]
        if picked is None or not self.paths.store.is_file():
            body = hubpages.note("There is no project with a run yet.", "warn")
            return self._page("Review", body, session, "/review")
        name = picked[0]
        head, rows, waiting = "", [], 0
        try:
            with Store.open(self.paths.store) as store:
                found = review.build_list(store, name, REVIEW_SHOWN)
            head = (
                f"Run {found.run.id}, commit {found.run.commit_sha[:10]}. "
                f"{found.open_total} item(s) wait for your decision."
            )
            rows = [
                hubpages.ReviewRow(item.item_id, review.describe(item.finding), item.decision is not None)
                for item in found.items
            ]
            waiting = found.waiting
        except review.ReviewError as err:
            problem = problem or str(err)
        except (StoreError, sqlite3.Error):
            problem = "The store cannot be read."
        body = hubpages.review_page(
            name, names, head, rows, waiting, review.REJECT_REASONS, session.csrf, one_line(message, 300), one_line(problem, 300)
        )
        return self._page("Review", body, session, "/review")

    def _decide(self, form: dict[str, str]) -> Response:
        picked = self._pick(form.get("project", ""))
        if picked is None or not form.get("project") or not self.paths.store.is_file():
            return _plain(400, "This project is not known.")
        name = picked[0]
        try:
            choice = ReviewChoice(form.get("choice", ""))
        except ValueError:
            return _plain(400, "This decision is not known.")
        reason = form.get("reason", "") if choice is ReviewChoice.REJECT else ""
        try:
            with Store.open(self.paths.store) as store:
                item = review.decide(store, name, form.get("item", ""), choice, reason)
        except review.ReviewError as err:
            return _redirect("/review", project=name, done=str(err))
        except (StoreError, sqlite3.Error):
            return _redirect("/review", project=name, done="The store cannot be used.")
        return _redirect("/review", project=name, done=f"Stored: {choice.value} for {item.item_id}.")

    # ----------------------------------------------------------------- ask

    def _questions(self) -> list[tuple[str, str]]:
        return list(recipes.RECIPES.items())

    def _ask_form(self, wanted: str, session: Session, **shown: str) -> Response:
        picked = self._pick(wanted)
        names = [name for name, _folder, config in self._projects() if config is not None]
        if picked is None:
            return self._page("Ask", hubpages.note("There is no project yet.", "warn"), session, "/ask")
        name, _folder, config = picked
        body = hubpages.ask_page(name, names, self._questions(), config.llm.enabled, session.csrf, **shown)
        return self._page("Ask", body, session, "/ask")

    def _ask(self, form: dict[str, str], session: Session) -> Response:
        picked = self._pick(form.get("project", ""))
        question = form.get("question", "")
        words = one_line(form.get("words", ""), chat.MAX_QUESTION_CHARS)
        if picked is None:
            return _plain(400, "This project is not known.")
        name, folder, config = picked
        shown = {"chosen": question, "typed": words}
        wants_model = question == "auto" or form.get("explain") == "on"
        if question != "auto" and question not in recipes.RECIPES:
            return self._ask_form(name, session, problem="Pick a question.", **shown)
        if not self.paths.store.is_file():
            return self._ask_form(name, session, problem="There is no run yet.", **shown)
        client: LlmClient | None = None
        try:
            if wants_model:
                if not config.llm.enabled:
                    raise LlmError("The local model is OFF for this project.")
                client = LlmClient(config.llm, self.paths.llm_log)
            route = chat.pick_recipe(client, words) if question == "auto" and client is not None else chat.Route(
                recipe=question, argument=words
            )
            with Store.open(self.paths.store) as store:
                context = recipes.Context(store, name, folder, index_file(self.paths.index, name))
                answer = chat.run_route(context, route)
            # The store is closed here: the model can take a minute.
            summary = ""
            if client is not None and answer.evidence:
                made = chat.summarize(client, answer, words if question == "auto" else None)
                summary = chat.render_summary(made) if made is not None else ""
        except (recipes.AskError, LlmError) as err:
            return self._ask_form(name, session, problem=one_line(str(err), 400), **shown)
        except (StoreError, sqlite3.Error):
            return self._ask_form(name, session, problem="The store cannot be read.", **shown)
        text = recipes.render_answer(answer, summary_follows=True)
        return self._ask_form(name, session, answer=text, summary=summary, **shown)

    # -------------------------------------------------------------- status

    def _machine_text(self) -> str:
        now = self._clock()
        if self._machine is None or now - self._machine[0] > MACHINE_CACHE_S:
            self._machine = (now, render_text(collect()))
        return self._machine[1]

    def _status(self, session: Session, message: str = "") -> Response:
        queue = [f"{len(runqueue.waiting_notes(self.paths.queue))} note(s) wait for the worker."]
        if self.paths.store.is_file():
            try:
                with Store.open(self.paths.store) as store:
                    jobs = store.jobs_with_status(JobStatus.QUEUED)
                queue.append(f"{len(jobs)} run(s) are in the queue.")
                for job in jobs[:20]:
                    folder, commit, trigger = runqueue.job_facts(job)
                    queue.append(f"job {job.id}: {Path(folder).name} commit {commit[:10]} ({trigger})")
            except (StoreError, sqlite3.Error):
                queue.append("The store cannot be read.")
        shown_scopes: list[tuple[str, str]] = []
        for name, _folder, config in self._projects():
            if config is None:
                continue
            try:
                shown_scopes.append((name, scopes.describe(scopes.load_scope(scopes.scope_file(self.paths.scopes, name)))))
            except scopes.ScopeError:
                shown_scopes.append((name, "This project has no valid scope file. So no API request is sent for it."))
        newest = backups.newest_backup(backups.default_backups(self.paths))
        backup_line = f"The newest backup in the tool folder: {newest.name}" if newest else "There is no backup in the tool folder."
        body = hubpages.status_page(
            self._machine_text(), queue, shown_scopes, backup_line, runqueue.is_stopped(self.paths), session.csrf, one_line(message, 300)
        )
        return self._page("Status", body, session, "/status")


# --------------------------------------------------------------------------
# The server
# --------------------------------------------------------------------------


def _handler(hub: Hub) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "qa-hub"
        sys_version = ""

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass  # a request can hold a token: nothing of it is written anywhere

        def _form(self) -> dict[str, str] | None:
            """The fields of a posted form. None: the request is not a form this hub takes."""
            kind = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return None
            if kind == "multipart/form-data":
                return self._upload(length)
            if not 0 <= length <= MAX_DRAIN_BYTES:
                return None
            # A body that will be refused is still read first. If the hub closed
            # the connection in the middle of it, the browser would show a
            # network error and not the answer.
            try:
                raw = self.rfile.read(length)
            except OSError:
                return None
            if kind != "application/x-www-form-urlencoded" or length > MAX_BODY_BYTES:
                return None
            try:
                fields = parse_qs(raw.decode("utf-8"), keep_blank_values=True, max_num_fields=MAX_FIELDS)
            except (ValueError, UnicodeDecodeError):
                return None
            # A name that starts with "_" is set only by the hub (the path of an upload).
            return {name: values[-1] for name, values in fields.items() if not name.startswith("_")}

        def _upload(self, length: int) -> dict[str, str] | None:
            """A form with one file. It is read only for a logged-in device (see Hub.may_upload)."""
            headers = {name.lower(): value for name, value in self.headers.items()}
            boundary = upload.boundary_of(self.headers.get("Content-Type", ""))
            path = urlsplit(self.path).path
            if boundary is None or not 0 < length <= MAX_UPLOAD_BYTES + MAX_BODY_BYTES or not hub.may_upload(path, headers):
                self.close_connection = True  # the body is not read
                return None
            try:
                fields, sent = upload.read_form(self.rfile, length, boundary, hub.uploads, max_file=MAX_UPLOAD_BYTES,
                                                max_fields=MAX_FIELDS)
            except (upload.UploadError, OSError):
                self.close_connection = True
                return None
            form = {name: value for name, value in fields.items() if not name.startswith("_")}
            if sent is not None:
                form["_upload"], form["_upload_name"] = str(sent[1]), sent[0]
            return form

        def _answer(self) -> None:
            parts = urlsplit(self.path)
            try:
                query = {name: values[-1] for name, values in parse_qs(parts.query, max_num_fields=MAX_FIELDS).items()}
            except ValueError:
                query = {}
            headers = {name.lower(): value for name, value in self.headers.items()}
            client = str(self.client_address[0])
            if hub.trust_proxy and client in ("127.0.0.1", "::1"):
                # Behind the web server of this machine, the visitor is the last address it adds.
                client = headers.get("x-forwarded-for", "").split(",")[-1].strip() or client
            form: dict[str, str] | None = {}
            if self.command == "POST":
                form = self._form()
            if form is None:
                response = _plain(400, "This request cannot be read.")
            else:
                try:
                    response = hub.respond(Request(self.command, parts.path, query, headers, form, client))
                except Exception as exc:  # noqa: BLE001 - one broken page must not stop the hub
                    # Only the class name: the text of an unknown error could hold a secret.
                    print(f"qa hub: a request failed ({type(exc).__name__})", file=sys.stderr)
                    response = _plain(500, "The hub has a problem with this page.")
                finally:
                    if form.get("_upload"):
                        Path(form["_upload"]).unlink(missing_ok=True)  # the page took a copy, or refused it
            try:
                self.send_response(response.status)
                for name, value in {**HEADERS, **response.headers}.items():
                    self.send_header(name, value)
                for cookie in response.cookies:
                    self.send_header("Set-Cookie", cookie)
                self.send_header("Content-Type", response.content_type)
                self.send_header("Content-Length", str(len(response.body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(response.body)
            except OSError:
                pass  # the browser did not wait

        do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _answer  # noqa: N815

    return Handler


class _Server(ThreadingHTTPServer):
    # On Windows this option would let a second program take a port that is in use.
    allow_reuse_address = os.name != "nt"


def make_server(hub: Hub) -> ThreadingHTTPServer:
    """The server of the hub. It listens on this machine only."""
    server = _Server(("127.0.0.1", hub.port), _handler(hub))
    server.daemon_threads = True
    return server


_STOP_SIGNALS = ("SIGTERM", "SIGHUP")


def _stop_now(_signum: int, _frame: object) -> None:
    for name in _STOP_SIGNALS:  # once is enough: a second SIGHUP of a closing terminal does not cut the clean-up short
        number = getattr(signal, name, None)
        if number is not None:
            try:
                signal.signal(number, signal.SIG_IGN)
            except (OSError, ValueError):
                pass
    raise KeyboardInterrupt


def stop_on_signals() -> None:
    """A closed terminal (SIGHUP) or a service stop (SIGTERM) ends the hub like Ctrl+C, so its clean-up at exit
    runs and stops QA Bot's virtual phone cleanly. A signal that is ignored already stays ignored: a hub started
    with nohup keeps running when its terminal closes."""
    if threading.current_thread() is not threading.main_thread():
        return  # signal handlers can only be set in the main thread
    for name in _STOP_SIGNALS:
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            if signal.getsignal(number) is signal.SIG_DFL:
                signal.signal(number, _stop_now)
        except (OSError, ValueError):
            pass


def serve(
    paths: QaPaths,
    port: int = DEFAULT_PORT,
    names: list[str] | None = None,
    *,
    public: bool = False,
    trust_proxy: bool = False,
    model: str = "",
) -> None:
    """Run the hub until it is stopped with Ctrl+C."""
    hub = Hub(paths, port, names, public=public, trust_proxy=trust_proxy, model=model)
    server = make_server(hub)
    try:
        hub.schedule.start()
        stop_on_signals()  # inside the try: a signal right after it ends the hub as cleanly as one later
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        try:
            print("The hub has stopped.", file=sys.stderr)
        except (OSError, ValueError):
            pass  # the terminal is gone (it was closed): nothing to tell, and not a problem with the port
