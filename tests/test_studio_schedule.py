"""Runs that start by themselves (qa.studio.schedule) and the messages about them (qa.studio.message)."""

from __future__ import annotations

import io
import json
import smtplib
import urllib.error
from datetime import datetime
from pathlib import Path

import pytest

from qa.studio import message, schedule
from qa.studio.db import Studio
from qa.studio.web import StudioWeb
from qa.studio.worker import Worker

TOKEN = "123456789:" + "A" * 35
FRIDAY = datetime(2026, 12, 25, 2, 0)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    studio = Studio(tmp_path / "studio.sqlite")
    project = studio.add_project(name="Shop", url="http://127.0.0.1:9/", description="", devices=["desktop"], may_change=False)
    studio.set_project_state(project.id, "ready")
    studio.add_case(project.id, feature="F", title="Open F", kind="positive", priority="high", page_url="", steps=[], checks=[], expected="", source="rule")
    worker = Worker(studio, tmp_path)
    monkeypatch.setattr(worker, "start", lambda: None)  # the runs stay in the queue
    return studio, project.id, worker, StudioWeb(studio, worker, tmp_path)


def test_a_run_starts_once_a_day_and_a_missed_one_later_on_the_same_day(world) -> None:  # noqa: ANN001
    studio, pid, worker, _web = world
    clock = [FRIDAY.replace(hour=1, minute=59)]
    plan = schedule.Scheduler(worker, clock=lambda: clock[0])
    studio.update_project(pid, run_days="week", run_at="02:00", last_auto="2026-12-24")
    assert plan.tick() == []
    clock[0] = FRIDAY.replace(hour=9)  # the computer was off at two
    [run] = plan.tick()
    assert studio.run(run).auto and plan.tick() == []
    studio.set_run_state(run, "done")
    clock[0] = datetime(2026, 12, 26, 9, 0)  # Saturday
    assert plan.tick() == [] and schedule.next_run(studio.project(pid), clock[0]) == datetime(2026, 12, 28, 2, 0)
    clock[0] = datetime(2026, 12, 28, 2, 0)
    assert len(plan.tick()) == 1
    clock[0] = datetime(2026, 12, 29, 2, 0)  # the run of Monday still works
    assert plan.tick() == [] and "a run is not finished yet" in studio.events(project_id=pid)[-1].text


def test_a_schedule_is_set_on_the_page(world) -> None:  # noqa: ANN001
    studio, pid, _worker, web = world
    assert web.post(f"/p/{pid}/schedule", {"days": "all", "at": "25:00"}, "c").status == 400
    assert web.post(f"/p/{pid}/schedule", {"days": "all", "at": "00:00"}, "c").status == 303
    project = studio.project(pid)
    assert not schedule.due(project, datetime.now())  # the time of today is over: it does not start at once
    page = web.get(f"/p/{pid}/settings", {}, "c")
    assert b"Next run:" in page.body
    web.post(f"/p/{pid}/schedule", {"days": "", "at": "00:00"}, "c")
    assert schedule.next_run(studio.project(pid), datetime.now()) is None


def _finished(studio: Studio, pid: int, state: str, *, auto: bool = True) -> int:
    run = studio.add_run(pid, ["desktop"], auto=auto)
    result = studio.add_result(run.id, studio.cases(pid)[0].id, "desktop")
    studio.finish_result(result.id, state, "", 1, 1)
    studio.set_run_state(run.id, "done")
    return run.id


def test_a_message_goes_out_only_when_it_was_asked_for(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    studio, pid, _worker, _web = world
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(message, "_telegram", lambda _token, _method, data: sent.append(data["text"]))
    message.after_run(studio, _finished(studio, pid, "failed"))
    assert not sent  # nothing is set up
    message.save(studio, message.Settings(token=TOKEN, chat="5"))
    message.after_run(studio, _finished(studio, pid, "passed"))
    message.after_run(studio, _finished(studio, pid, "failed", auto=False))
    assert not sent
    message.after_run(studio, _finished(studio, pid, "failed"), "http://127.0.0.1:8765")
    assert "Shop: 1 failed" in sent[0] and "Open F (desktop)" in sent[0] and "http://127.0.0.1:8765/run/" in sent[0]
    message.save(studio, message.Settings(when="auto", token=TOKEN, chat="5"))
    message.after_run(studio, _finished(studio, pid, "passed"))
    assert "All passed" in sent[1]


def test_new_problems_are_told_apart_from_old_ones(world) -> None:  # noqa: ANN001
    studio, pid, _worker, _web = world
    _finished(studio, pid, "passed")
    assert "New problems:\n- Open F" in message.text_of(studio, studio.run(_finished(studio, pid, "failed")))[1]
    assert "Still failing:\n- Open F" in message.text_of(studio, studio.run(_finished(studio, pid, "failed")))[1]


def test_the_secrets_are_not_shown_and_not_sent_to_another_server(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    studio, _pid, _worker, web = world

    def refuse(request, timeout):  # noqa: ANN001, ANN202
        raise urllib.error.HTTPError(request.full_url, 401, "no", {}, io.BytesIO(b""))

    monkeypatch.setattr(message.urllib.request, "urlopen", refuse)
    answer = web.post("/messages/telegram", {"token": TOKEN}, "c")
    assert answer.status == 400 and TOKEN.encode() not in answer.body and b"does not know this bot token" in answer.body
    monkeypatch.setattr(message.urllib.request, "urlopen", lambda _request, timeout: io.BytesIO(json.dumps(
        {"result": [{"message": {"chat": {"id": 5, "type": "private", "first_name": "Ann"}}}]}).encode()))
    assert web.post("/messages/telegram", {"token": TOKEN}, "c").status == 303
    form = {"to": "me@x.example", "host": "smtp.x.example", "port": "465", "user": "bot@x.example", "secret": "Mail-Secret-1"}
    assert web.post("/messages/email", {**form, "port": "25"}, "c").status == 400
    assert web.post("/messages/email", form, "c").status == 303
    page = web.get("/messages", {}, "c")
    assert b"To Ann" in page.body and TOKEN.encode() not in page.body and b"Mail-Secret-1" not in page.body
    assert web.post("/messages/email", {**form, "secret": "", "host": "other.example"}, "c").status == 400  # the kept password stays with its server
    assert web.post("/messages/email", {**form, "secret": "", "to": "you@x.example"}, "c").status == 303
    assert message.load(studio).password == "Mail-Secret-1"
    web.post("/messages/remove-email", {}, "c")
    web.post("/messages/remove-telegram", {}, "c")
    assert not message.load(studio).on and "Mail-Secret-1" not in studio.setting("messages") and TOKEN not in studio.setting("messages")


def test_an_email_is_sent_over_an_encrypted_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []

    class Server:
        def __init__(self, host: str, port: int, **_more: object) -> None:
            seen.append((host, port))

        def __enter__(self) -> Server:
            return self

        def __exit__(self, *_exc: object) -> None: ...

        def starttls(self, *, context: object) -> None:
            seen.append("tls")

        def login(self, _user: str, _password: str) -> None:
            seen.append("login")

        def send_message(self, mail) -> None:  # noqa: ANN001
            seen.append((mail["To"], mail["Subject"]))

    monkeypatch.setattr(smtplib, "SMTP", Server)
    settings = message.Settings(host="smtp.x.example", port=587, user="a@x.example", password="p", to="b@x.example")
    assert message.send(settings, "Shop\nBcc: evil@x.example", "text") == []
    assert seen == [("smtp.x.example", 587), "tls", "login", ("b@x.example", "Shop Bcc: evil@x.example")]
