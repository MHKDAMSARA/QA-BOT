"""Tests for the web hub. A real hub runs on 127.0.0.1 and a small "browser" talks to it."""

from __future__ import annotations

import http.client
import json
import re
import socket
import threading
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode

import pytest
from typer.testing import CliRunner

from qa import hubauth, runqueue
from qa.cli import app
from qa.studio.web import STUDIO_CSP
from qa.hub import HEADERS, Hub, Request, make_server
from qa.models import FindingKind, ProofLevel, Severity, TestOutcome
from qa.paths import QaPaths
from qa.scope import scope_file
from qa.store import Store
from tests.fake_ollama import MODEL, FakeOllama
from tests.history_helpers import add_run, finding, fingerprint, result, test_id
from tests.test_checkout import make_repo

EVIL = '<script>alert("x")</script>"><img src=x onerror=alert(1)>'
CSRF = re.compile(r'name="csrf" value="([^"]+)"')
QA_TOML = '[project]\nname = "demo"\n[sandbox]\nbackend = "none"\n'


def _free_port() -> int:
    with closing(socket.socket()) as free:
        free.bind(("127.0.0.1", 0))
        return int(free.getsockname()[1])


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)


class Browser:
    """Keeps the cookie of the hub, like a browser does."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.cookie = ""
        self.origin = f"http://127.0.0.1:{port}"

    def _send(self, method: str, path: str, body: bytes | None, headers: dict[str, str]) -> tuple[int, dict[str, str], str]:
        sent = {"Host": f"127.0.0.1:{self.port}", **headers}
        if self.cookie and "Cookie" not in sent:
            sent["Cookie"] = self.cookie
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for name, value in sent.items():
                connection.putheader(name, value)
            if body is not None:
                connection.putheader("Content-Length", str(len(body)))
            connection.endheaders(body)
            answer = connection.getresponse()
            text = answer.read().decode("utf-8", "replace")  # a picture is not text
            found = {name.lower(): value for name, value in answer.getheaders()}
        finally:
            connection.close()
        if "set-cookie" in found:
            self.cookie = found["set-cookie"].split(";")[0]
        return answer.status, found, text

    def get(self, path: str, **headers: str) -> tuple[int, dict[str, str], str]:
        return self._send("GET", path, None, headers)

    def post(self, path: str, fields: dict[str, str], **headers: str) -> tuple[int, dict[str, str], str]:
        sent = {"Content-Type": "application/x-www-form-urlencoded", "Origin": self.origin, **headers}
        return self._send("POST", path, urlencode(fields).encode("utf-8"), sent)

    def csrf(self, path: str = "/status") -> str:
        found = CSRF.search(self.get(path)[2])
        assert found is not None, "this page has no form"
        return found.group(1)

    def login(self, token: str) -> None:
        status, headers, _text = self.post("/login", {"token": token})
        assert status == 303 and headers["location"] == "/", status


class World:
    def __init__(self, tmp_path: Path, names: list[str] | None = None) -> None:
        self.paths = QaPaths(home=(tmp_path / "home").resolve()).ensure()
        self.project = (tmp_path / "demo").resolve()
        make_repo(self.project, {"qa.toml": QA_TOML, "a.txt": "x\n"})
        runqueue.register(self.paths, self.project)
        with Store.open(self.paths.store) as store:
            add_run(
                store,
                results=[result("ok"), result("bad", TestOutcome.FAILED, 0.2, "AssertionError", f"assert 1 == 2 {EVIL}")],
                findings=[
                    finding(test_id("bad"), FindingKind.TEST_FAILURE, proof=ProofLevel.REPRODUCED, message=f"assert {EVIL}"),
                    finding("sql-rule", severity=Severity.HIGH, message="Possible SQL injection."),
                ],
            )
            add_run(store, project="secret-other-project", results=[result("elsewhere")])
        self.token = hubauth.new_token(self.paths.home)
        self.clock = Clock()
        self.hub = Hub(self.paths, _free_port(), names, sleep=self.clock.sleep, clock=self.clock)
        self.server = make_server(self.hub)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def browser(self, logged_in: bool = True) -> Browser:
        browser = Browser(self.hub.port)
        if logged_in:
            browser.login(self.token)
        return browser

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    made = World(tmp_path)
    yield made
    made.stop()


def test_the_hub_listens_on_this_machine_only(world: World) -> None:
    assert world.server.server_address[0] == "127.0.0.1"  # never on an address that another machine can reach


# ---- without a login nothing is shown ---------------------------------------


def test_without_a_login_there_is_nothing(world: World) -> None:
    browser = world.browser(logged_in=False)
    for path in ("/", "/runs", "/runs/1", "/review", "/ask", "/status", "/review?project=demo", "/no-such-page"):
        status, headers, text = browser.get(path)
        assert (status, headers["location"], text) == (303, "/login", ""), path
    for path in ("/review/decide", "/ask", "/status/stop", "/logout"):
        status, _headers, text = browser.post(path, {"project": "demo", "csrf": "x"})
        assert status == 403 and "demo" not in text, path
    assert not runqueue.is_stopped(world.paths)
    status, _headers, text = browser.get("/login")
    assert status == 200 and "Login token" in text
    assert "demo" not in text and "sql-rule" not in text  # the login page says nothing about your projects
    status, headers, text = browser.get("/static/hub.css")
    assert status == 200 and headers["content-type"].startswith("text/css") and "font-family" in text
    assert json.loads(browser.get("/static/manifest.webmanifest")[2])["start_url"] == "/"


def test_a_wrong_token_is_slow_and_many_wrong_tokens_close_the_login(world: World) -> None:
    browser = world.browser(logged_in=False)
    for count in range(1, 6):
        status, _headers, text = browser.post("/login", {"token": f"wrong-{count}"})
        assert status == 403 and "This token is not right." in text and browser.cookie == ""
        assert len(world.clock.slept) == count
    # The login is closed now, also for the right token.
    status, _headers, text = browser.post("/login", {"token": world.token})
    assert status == 429 and "Too many wrong tries" in text and browser.cookie == ""
    world.clock.now += 301
    browser.login(world.token)
    assert browser.get("/runs")[0] == 200
    for empty in ("", "x" * 5000):
        assert world.browser(logged_in=False).post("/login", {"token": empty})[0] == 403


def test_a_login_gives_a_cookie_that_a_script_cannot_read(world: World) -> None:
    browser = world.browser(logged_in=False)
    status, headers, _text = browser.post("/login", {"token": world.token})
    cookie = headers["set-cookie"]
    assert status == 303 and cookie.startswith("qa_hub=")
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Path=/" in cookie and "Secure" not in cookie
    assert world.token not in cookie
    assert browser.get("/login")[1]["location"] == "/"  # already logged in


def test_every_answer_has_the_safety_headers(world: World) -> None:
    browser = world.browser()
    for path in ("/runs", "/runs/1", "/review", "/ask", "/status", "/login", "/nothing", "/static/hub.css", "/"):
        headers = browser.get(path)[1]
        for name, value in HEADERS.items():
            if name == "Cache-Control" and path.startswith("/static/"):
                continue
            if name == "Content-Security-Policy" and path == "/":
                # The pages of the AI QA engineer: the one script file of the tool, and nothing else.
                assert headers[name.lower()] == STUDIO_CSP, path
                continue
            assert headers[name.lower()] == value, (path, name)
    assert "default-src 'none'" in STUDIO_CSP and "script-src 'self';" in STUDIO_CSP and "unsafe" not in STUDIO_CSP
    policy = HEADERS["Content-Security-Policy"]
    assert "default-src 'none'" in policy and "script-src" not in policy and "frame-ancestors 'none'" in policy
    for path in ("/runs", "/review", "/ask", "/status"):
        text = browser.get(path)[2]
        assert "<script" not in text.lower() and " style=" not in text and "javascript:" not in text.lower()


# ---- where a request may come from ------------------------------------------


def test_the_host_header_must_be_an_address_of_the_hub(world: World) -> None:
    browser = world.browser()
    for host in ("evil.example", "127.0.0.1:1", "", f"127.0.0.1:{world.hub.port}.evil.example"):
        status, _headers, text = browser.get("/runs", Host=host)
        assert status == 421 and "demo" not in text, host
        assert browser.post("/status/stop", {"csrf": browser.csrf()}, Host=host)[0] == 421
    assert browser.get("/runs", Host=f"localhost:{world.hub.port}")[0] == 200
    assert not runqueue.is_stopped(world.paths)


def test_a_form_must_come_from_a_page_of_the_hub_and_carry_its_secret(world: World) -> None:
    browser = world.browser()
    token = browser.csrf()
    cases: list[tuple[dict[str, str], dict[str, str]]] = [
        ({"csrf": token}, {"Origin": "https://evil.example"}),
        ({"csrf": token}, {"Origin": "null"}),
        ({"csrf": token}, {"Origin": "", "Referer": "https://evil.example/page"}),
        ({"csrf": token}, {"Origin": ""}),  # no Origin and no Referer
        ({}, {}),  # from the right page, but without the secret value
        ({"csrf": "guessed"}, {}),
        ({"csrf": token + "x"}, {}),
    ]
    for fields, headers in cases:
        assert browser.post("/status/stop", fields, **headers)[0] == 403, (fields, headers)
        assert not runqueue.is_stopped(world.paths)
    # A form of another logged-in device cannot be used with this cookie.
    other = world.browser()
    assert other.post("/status/stop", {"csrf": token})[0] == 403
    # The Referer is enough when a browser sends no Origin.
    status, headers, _text = browser.post("/status/stop", {"csrf": token}, Origin="", Referer=browser.origin + "/status")
    assert status == 303 and runqueue.is_stopped(world.paths)


def test_requests_that_the_hub_cannot_read_are_refused(world: World) -> None:
    browser = world.browser()
    token = browser.csrf()
    assert browser._send("PUT", "/status/stop", b"", {})[0] == 405
    assert browser._send("DELETE", "/runs/1", None, {})[0] == 405
    json_body = json.dumps({"csrf": token}).encode()
    assert browser._send("POST", "/status/stop", json_body, {"Content-Type": "application/json", "Origin": browser.origin})[0] == 400
    assert browser.post("/status/stop", {"csrf": token, "filler": "x" * 70_000})[0] == 400
    assert browser.post("/no-such-action", {"csrf": token})[0] == 404
    assert not runqueue.is_stopped(world.paths)
    for path in ("/static/../hub.py", "/static/hub.css/../../x", "/runs/abc", "/runs/1/../../etc", "/runs/999"):
        assert browser.get(path)[0] == 404, path


def test_the_name_in_your_private_network(tmp_path: Path) -> None:
    world = World(tmp_path, names=["My-PC.tailnet.example"])
    try:
        browser = world.browser(logged_in=False)
        host = "my-pc.tailnet.example"
        status, headers, _text = browser.post("/login", {"token": world.token}, Host=host, Origin=f"https://{host}")
        assert status == 303 and "Secure" in headers["set-cookie"]  # behind https the cookie is for https only
        assert browser.get("/runs", Host=host)[0] == 200
        assert browser.post("/login", {"token": world.token}, Host=host, Origin=f"http://{host}")[0] == 403
        assert browser.get("/runs", Host="other.tailnet.example")[0] == 421
    finally:
        world.stop()


# ---- the pages ---------------------------------------------------------------


def test_the_dashboard_shows_the_numbers_of_the_newest_run(world: World) -> None:
    browser = world.browser()
    assert browser.get("/")[0] == 200  # the home page of the AI QA engineer
    status, _headers, text = browser.get("/dashboard")
    assert status == 200 and "demo" in text and "secret-other-project" not in text
    assert "<b>1/2</b><span>tests passed</span>" in text and "needs a look" in text
    assert "<b>1</b><span>bugs with proof</span>" in text  # the reproduced test failure
    assert "<b>2</b><span>wait for your decision</span>" in text
    assert 'href="/runs/1"' in text and 'href="/review?project=demo"' in text
    assert "<script" not in text.lower() and " style=" not in text
    assert world.browser(logged_in=False).get("/dashboard")[0] == 303


def test_the_run_button_puts_a_run_into_the_queue(world: World) -> None:
    started: list[int] = []
    world.hub._start_worker = lambda: started.append(1)  # the test starts no real run
    browser = world.browser()
    text = browser.get("/dashboard")[2]
    assert 'action="/run"' in text and "What is checked" in text and "Android app" in text
    token = browser.csrf("/dashboard")
    status, headers, _text = browser.post("/run", {"csrf": token, "project": "demo"})
    assert status == 303 and "A+run+of+demo+was+started." in headers["location"] and started == [1]
    with Store.open(world.paths.store) as store:
        (job,) = store.jobs_with_status("queued")  # type: ignore[arg-type]
    assert runqueue.job_facts(job)[0] == str(world.project) and runqueue.job_facts(job)[2] == "manual"
    assert "already+waits" in browser.post("/run", {"csrf": token, "project": "demo"})[1]["location"]
    # Only a registered project, only with the secret of the session, and not while runs are stopped.
    assert browser.post("/run", {"csrf": token, "project": "secret-other-project"})[0] == 400
    assert browser.post("/run", {"project": "demo"})[0] == 403
    runqueue.set_stopped(world.paths, True)
    assert "Runs+are+stopped" in browser.post("/run", {"csrf": token, "project": "demo"})[1]["location"]
    assert 'action="/run"' not in browser.get("/dashboard")[2] and started == [1, 1]


def test_runs_are_listed_and_a_report_is_plain_text(world: World) -> None:
    browser = world.browser()
    status, _headers, text = browser.get("/runs")
    assert status == 200 and "<h2>demo</h2>" in text and 'href="/runs/1"' in text
    assert "1 of 2 passed" in text and "secret-other-project" not in text  # only registered projects
    status, _headers, text = browser.get("/runs/1")
    assert status == 200 and "# QA report: `demo`" in text and "Possible SQL injection." in text
    assert browser.get("/runs/2")[0] == 404  # a run of a project that is not registered
    assert browser._send("HEAD", "/runs", None, {})[2] == ""


def test_text_from_tools_is_never_run_as_html(world: World) -> None:
    browser = world.browser()
    pages = [browser.get(path)[2] for path in ("/runs/1", "/review")]
    pages.append(browser.post("/ask", {"csrf": browser.csrf("/ask"), "project": "demo", "question": "why-failed", "words": "bad"})[2])
    pages.append(browser.post("/ask", {"csrf": browser.csrf("/ask"), "project": "demo", "question": "code", "words": EVIL})[2])
    pages.append(browser.get("/review?" + urlencode({"project": "demo", "done": EVIL}))[2])
    pages.append(browser.get("/status?" + urlencode({"done": EVIL}))[2])
    for text in pages:
        assert "<script>" not in text and "<img" not in text and 'onerror=alert(1)>' not in text
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in pages[0]
    assert "&lt;script&gt;" in pages[1] and "&lt;script&gt;" in pages[2] and "&lt;script&gt;" in pages[4]
    assert 'value="&lt;script&gt;' in pages[3]  # what you typed comes back into the field, as text


def test_the_review_can_be_done_in_the_browser(world: World) -> None:
    browser = world.browser()
    status, _headers, text = browser.get("/review")
    bad, sql = fingerprint(test_id("bad"))[:8], fingerprint("sql-rule")[:8]
    assert status == 200 and "2 item(s) wait for your decision." in text
    assert text.index(bad) < text.index(sql)  # the reproduced failure is first: code sets the order
    token = browser.csrf("/review")

    status, headers, _text = browser.post(
        "/review/decide", {"csrf": token, "project": "demo", "item": sql, "choice": "reject", "reason": "no reason at all"}
    )
    assert status == 303 and "To+reject%2C+give+one+of+these+reasons" in headers["location"]
    status, headers, _text = browser.post(
        "/review/decide", {"csrf": token, "project": "demo", "item": sql, "choice": "reject", "reason": "false-positive"}
    )
    assert status == 303
    text = browser.get(headers["location"])[2]
    assert f"Stored: reject for {sql}." in text and "1 item(s) wait for your decision." in text
    assert browser.post("/review/decide", {"csrf": token, "project": "demo", "item": bad, "choice": "accept"})[0] == 303
    assert "0 item(s) wait for your decision." in browser.get("/review")[2]
    with Store.open(world.paths.store) as store:
        decisions = {key: (value.decision.value, value.reason) for key, value in store.review_decisions("demo").items()}
        actions = [entry.action for entry in store.audit_entries()]
    assert decisions == {fingerprint("sql-rule"): ("reject", "false-positive"), fingerprint(test_id("bad")): ("accept", "")}
    assert actions.count("review.decision") == 2  # the audit log has both

    for fields in ({"choice": "delete"}, {"choice": "accept", "project": "secret-other-project"}, {"choice": "accept", "project": ""}):
        sent = {"csrf": token, "project": "demo", "item": bad, **fields}
        assert browser.post("/review/decide", sent)[0] == 400


def test_the_fixed_questions_can_be_asked(world: World) -> None:
    browser = world.browser()
    status, _headers, text = browser.get("/ask")
    assert status == 200 and 'value="why-failed"' in text and 'value="summary"' in text
    assert 'value="auto"' not in text and 'name="explain"' not in text  # the model is off for this project
    token = browser.csrf("/ask")

    def ask(question: str, words: str = "", **more: str) -> str:
        status, _headers, text = browser.post("/ask", {"csrf": token, "project": "demo", "question": question, "words": words, **more})
        assert status == 200
        return text

    assert "2 tests: 1 passed, 1 failed" in ask("summary")
    assert "had the outcome: failed." in ask("why-failed", "bad")
    assert "has no test with this ID" in ask("why-failed", "no-such-test")
    assert "Pick a question." in ask("delete-everything")
    assert "The local model is OFF for this project." in ask("auto", "what happened?")
    assert "The local model is OFF for this project." in ask("summary", explain="on")
    assert browser.post("/ask", {"csrf": token, "project": "secret-other-project", "question": "summary"})[0] == 400


def test_questions_with_the_local_model(world: World, ollama: FakeOllama) -> None:
    llm = f'[llm]\nenabled = true\nbase_url = "{ollama.base_url}"\nmodel = "{MODEL}"\ntimeout_s = 20\n'
    (world.project / "qa.toml").write_text(QA_TOML + llm, encoding="utf-8")
    browser = world.browser()
    assert 'value="auto"' in browser.get("/ask")[2]
    token = browser.csrf("/ask")
    summary = {"can_answer": True, "sentences": [{"text": f"One test failed. {EVIL}", "labels": ["S2"]}]}
    ollama.answers = [json.dumps({"recipe": "summary", "argument": ""}), json.dumps(summary)]
    status, _headers, text = browser.post(
        "/ask", {"csrf": token, "project": "demo", "question": "auto", "words": "what happened in the run?"}
    )
    assert status == 200 and "2 tests: 1 passed, 1 failed" in text
    assert "Summary by the local model" in text and "One test failed." in text and "[S2]" in text
    assert "<script>" not in text and "A model wrote this summary." in text  # model text is plain text too


def test_the_status_page_shows_the_scope_and_has_the_stop_switch(world: World) -> None:
    scope_file(world.paths.scopes, "demo").write_text(
        'environment = "test"\n[[target]]\nbase_url = "http://127.0.0.1:8000"\n', encoding="utf-8"
    )
    browser = world.browser()
    status, _headers, text = browser.get("/status")
    assert status == 200 and "target http://127.0.0.1:8000 (this machine)" in text and "Environment: test" in text
    assert "This page only shows the scope file." in text and "0 note(s) wait for the worker." in text
    assert "There is no backup in the tool folder." in text and "Machine" in text
    # The scope can only be read here: no form of the hub can change it.
    actions = set(re.findall(r'action="([^"]+)"', "".join(browser.get(path)[2] for path in ("/runs", "/review", "/ask", "/status"))))
    assert actions == {"/logout", "/review/decide", "/ask", "/status/stop"}

    token = browser.csrf()
    status, headers, _text = browser.post("/status/stop", {"csrf": token})
    assert status == 303 and runqueue.is_stopped(world.paths)
    text = browser.get(headers["location"])[2]
    assert "Runs are stopped." in text and "Runs are STOPPED." in text and 'action="/status/resume"' in text
    assert "Stopped by you" in browser.get("/runs")[2]  # the banner is on every page
    assert browser.post("/status/resume", {"csrf": token})[0] == 303 and not runqueue.is_stopped(world.paths)


# ---- the end of a session -----------------------------------------------------


def test_log_out_a_new_token_and_time_end_a_session(world: World) -> None:
    browser = world.browser()
    status, headers, _text = browser.post("/logout", {"csrf": browser.csrf()})
    assert status == 303 and headers["location"] == "/login" and "Max-Age=0" in headers["set-cookie"]
    assert browser.get("/runs")[0] == 303

    first, second = world.browser(), world.browser()
    world.clock.now += hubauth.SESSION_SECONDS + 1
    assert first.get("/runs")[0] == 303  # too old

    third = world.browser()
    new_token = hubauth.new_token(world.paths.home)  # the step for a lost phone
    assert third.get("/runs")[0] == 303 and second.get("/runs")[0] == 303
    assert world.browser(logged_in=False).post("/login", {"token": world.token})[0] == 403  # the old token is dead
    fresh = world.browser(logged_in=False)
    fresh.login(new_token)
    assert fresh.get("/runs")[0] == 200


def test_only_a_hash_of_the_token_is_stored(tmp_path: Path) -> None:
    token = hubauth.new_token(tmp_path)
    stored = hubauth.hub_file(tmp_path).read_text(encoding="utf-8")
    assert len(token) >= 40 and token not in stored and set(json.loads(stored)) == {"version", "made_at", "salt", "hash"}
    check = hubauth.TokenCheck(tmp_path)
    assert check.matches(token) and not check.matches(token[:-1]) and not check.matches("")
    assert not hubauth.TokenCheck(tmp_path / "no-hub-here").matches(token)
    hubauth.hub_file(tmp_path).write_text("{broken", encoding="utf-8")
    with pytest.raises(hubauth.HubAuthError, match="cannot be read"):
        check.matches(token)


# ---- the stop switch and the commands -----------------------------------------


def test_the_worker_starts_nothing_while_the_stop_switch_is_on(world: World) -> None:
    runqueue.write_note(world.paths.queue, world.project, "a" * 40)
    runqueue.set_stopped(world.paths, True)
    calls: list[str] = []

    def run(*_args: object, **kwargs: object) -> object:
        calls.append(str(kwargs.get("commit")))
        raise AssertionError("no run may start")

    report = runqueue.work_once(world.paths, nightly=True, run=run)  # type: ignore[arg-type]
    assert report.stopped and calls == [] and report.results == [] and report.nightly_added == 0
    assert len(runqueue.waiting_notes(world.paths.queue)) == 1  # the note waits, it is not lost
    assert runqueue.render_work(report) == runqueue.STOPPED + "\n"
    runqueue.set_stopped(world.paths, False)
    runqueue.set_stopped(world.paths, False)  # twice is fine
    assert not runqueue.work_once(world.paths, run=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x"))).stopped


def test_hub_and_stop_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = (tmp_path / "qa-home").resolve()
    monkeypatch.setenv("QA_HOME", str(home))

    def qa(*args: str) -> tuple[int, str]:
        outcome = CliRunner().invoke(app, list(args))
        assert "Traceback" not in outcome.output
        return outcome.exit_code, outcome.output

    code, output = qa("hub", "serve")
    assert code == 2 and 'Use "qa hub token" first.' in output
    code, output = qa("hub", "token")
    token = output.splitlines()[1]
    assert code == 0 and hubauth.TokenCheck(home).matches(token) and "shown only now" in output
    assert qa("stop")[0] == 0 and runqueue.is_stopped(QaPaths(home=home))
    code, output = qa("work")
    assert code == 0 and output.strip() == runqueue.STOPPED
    assert qa("resume") == (0, "Runs are on again.\n") and not runqueue.is_stopped(QaPaths(home=home))


# ---- the login page: the intro video, and hold Space --------------------------------


def _ask(hub: Hub, method: str, path: str, *, client: str = "127.0.0.1", cookie: str = "", form: dict[str, str] | None = None,
         **headers: str):  # type: ignore[no-untyped-def]
    sent = {"host": f"127.0.0.1:{hub.port}", "origin": f"http://127.0.0.1:{hub.port}", **({"cookie": cookie} if cookie else {}),
            **{name.lower(): value for name, value in headers.items()}}
    return hub.respond(Request(method, path, {}, sent, form or {}, client))


def test_this_computer_comes_in_by_holding_space(world: World) -> None:
    from qa import hubintro

    browser = world.browser(logged_in=False)
    status, headers, text = browser.get("/login")
    assert status == 200 and headers["content-security-policy"] == hubintro.LOGIN_CSP
    assert 'action="/login/hold"' in text and "/static/intro.mp4?v=" in text and "/static/login.js?v=" in text
    assert "autoplay" in text and "muted" in text and "playsinline" in text and "Login token" in text  # the token too, folded away
    assert "script-src 'self'" in hubintro.LOGIN_CSP and "media-src 'self'" in hubintro.LOGIN_CSP and "unsafe" not in hubintro.LOGIN_CSP
    status, headers, _text = browser.post("/login/hold", {})
    assert status == 303 and headers["location"] == "/" and browser.cookie.startswith("qa_hub=")
    assert browser.get("/runs")[0] == 200
    evil = world.browser(logged_in=False)
    assert evil.post("/login/hold", {}, Origin="https://evil.example")[0] == 403 and evil.cookie == ""  # only from its own page


def test_another_device_types_the_token_once_then_holds_space(world: World) -> None:
    hub = world.hub
    far = "198.51.100.7"  # a browser on another machine
    page = _ask(hub, "GET", "/login", client=far)
    assert b'action="/login/hold"' not in page.body and b'name="remember"' in page.body
    refused = _ask(hub, "POST", "/login/hold", client=far)
    assert refused.status == 403 and b"This device is not known yet" in refused.body and "Set-Cookie" not in refused.headers
    good = _ask(hub, "POST", "/login", client=far, form={"token": world.token, "remember": "1"})
    assert good.status == 303 and good.headers["Set-Cookie"].startswith("qa_hub=") and len(good.cookies) == 1
    device = good.cookies[0]
    assert device.startswith("qa_device=") and "Path=/login;" in device and "HttpOnly" in device and "SameSite=Strict" in device
    secret = device.split(";")[0].split("=", 1)[1]
    stored = (world.paths.home / hubauth.DEVICES_FILE).read_text()
    assert secret not in stored and world.token not in stored  # only a hash of the device secret is kept
    cookie = f"qa_device={secret}"
    assert b'action="/login/hold"' in _ask(hub, "GET", "/login", client=far, cookie=cookie).body
    held = _ask(hub, "POST", "/login/hold", client=far, cookie=cookie)
    assert held.status == 303 and held.headers["Set-Cookie"].startswith("qa_hub=")
    assert _ask(hub, "POST", "/login/hold", client=far, cookie="qa_device=guessed-" + secret[8:]).status == 403
    plain = _ask(hub, "POST", "/login", client=far, form={"token": world.token})
    assert plain.status == 303 and plain.cookies == []  # without "remember", nothing is remembered
    hubauth.new_token(world.paths.home)  # a new token forgets every device
    assert _ask(hub, "POST", "/login/hold", client=far, cookie=cookie).status == 403


def test_behind_a_web_server_this_computer_is_not_trusted(tmp_path: Path) -> None:
    paths = QaPaths(home=(tmp_path / "home").resolve()).ensure()
    hubauth.new_token(paths.home)
    clock = Clock()
    proxied = Hub(paths, _free_port(), ["qa.example.com"], sleep=clock.sleep, clock=clock, trust_proxy=True)
    # Through the web server every request comes from 127.0.0.1: that proves nothing.
    answer = proxied.respond(Request("POST", "/login/hold", {}, {"host": "qa.example.com", "origin": "https://qa.example.com"}, {}, "127.0.0.1"))
    assert answer.status == 403
    public = Hub(paths, _free_port(), sleep=clock.sleep, clock=clock, public=True)
    assert _ask(public, "POST", "/login/hold").status == 403


def test_the_video_is_sent_whole_or_in_parts(world: World) -> None:
    from qa import hubintro

    browser = world.browser(logged_in=False)
    size = len(hubintro.file_bytes("/static/intro.mp4"))
    status, headers, _text = browser.get("/static/intro.mp4")
    assert status == 200 and headers["content-type"] == "video/mp4" and headers["accept-ranges"] == "bytes" and 50_000 < size < 2_000_000
    status, headers, _text = browser.get("/static/intro.mp4", Range="bytes=0-99")
    assert status == 206 and headers["content-range"] == f"bytes 0-99/{size}" and headers["content-length"] == "100"
    assert browser.get("/static/intro.mp4", Range=f"bytes={size}-")[0] == 416
    assert browser.get("/static/intro.webm")[1]["content-type"] == "video/webm"
    assert browser.get("/static/login.js")[1]["content-type"].startswith("text/javascript")
