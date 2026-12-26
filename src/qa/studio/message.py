"""Messages about runs, by Telegram or email, when nobody looks at the dashboard.

Off until the owner sets it up on the page "Messages". A message holds the name of the project, the numbers of the run and
the titles of the tests that fail. It goes only to the one chat and the one address that the owner gave. Every connection is
encrypted, and the password or token is never in an error text.
"""

from __future__ import annotations

import json
import re
import smtplib
import ssl
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields
from email.message import EmailMessage
from typing import Any

from qa.studio.db import Run, Studio
from qa.studio.summary import change, verdict

WHEN = {"problem": "When a scheduled run finds a problem", "auto": "After every scheduled run", "all": "After every run"}
TIMEOUT_S = 20
MAX_LINES = 10
_TOKEN = re.compile(r"\d{5,20}:[\w-]{30,100}")
_ADDRESS = re.compile(r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+")
_HOST = re.compile(r"[A-Za-z0-9.-]{3,200}")


class MessageError(Exception):
    """Why a message could not be sent. One sentence, without a secret."""


@dataclass
class Settings:
    when: str = "problem"
    token: str = ""  # Telegram: the bot
    chat: str = ""
    chat_name: str = ""
    host: str = ""  # email
    port: int = 465
    user: str = ""
    password: str = ""
    to: str = ""

    @property
    def on(self) -> bool:
        return bool(self.token and self.chat) or bool(self.host and self.to)


def load(studio: Studio) -> Settings:
    try:
        kept = json.loads(studio.setting("messages") or "{}")
    except ValueError:
        kept = {}
    return Settings(**{f.name: kept[f.name] for f in fields(Settings) if f.name in kept})


def save(studio: Studio, settings: Settings) -> None:
    studio.set_setting("messages", json.dumps(asdict(settings)))


# ---------------------------------------------------------------- the text

def is_problem(run: Run, counts: dict[str, int]) -> bool:
    return run.state != "done" or verdict(counts)[0] in ("failed", "unknown")


def text_of(studio: Studio, run: Run, link: str = "") -> tuple[str, str]:
    """(the subject, the text) for a run that ended."""
    project = studio.project(run.project_id)
    counts = studio.counts(run.id)
    words = verdict(counts)[1] if run.state == "done" else "the run did not finish"
    lines = [f"Run {run.number}{' (scheduled)' if run.auto else ''}: {counts['passed']} passed, {counts['failed']} failed, "
             f"{counts['skipped'] + counts['blocked']} not run."]
    if run.state != "done" and run.note:
        lines.append(run.note)
    results = studio.results(run.id)
    failed = [(r.case_id, r.device) for r in results if r.state == "failed"]
    if failed:
        before = next((r for r in studio.runs(project.id, limit=50) if r.id < run.id and r.state == "done" and not r.picks), None)
        new = failed
        if before is not None:
            moved = change(before, studio.results(before.id), results)
            new = moved.broken + moved.new_failed
        cases = {c.id: c for c in studio.cases(project.id, retired=True)}
        for title, group in (("New problems", new), ("Still failing", [f for f in failed if f not in set(new)])):
            screens: dict[int, list[str]] = {}
            for case_id, device in group:
                screens.setdefault(case_id, []).append(device)
            if screens:
                lines += ["", f"{title}:"]
                lines += [f"- {cases[i].title if i in cases else 'A test'} ({', '.join(on)})" for i, on in list(screens.items())[:MAX_LINES]]
                if len(screens) > MAX_LINES:
                    lines.append(f"- and {len(screens) - MAX_LINES} more")
    if link:
        lines += ["", f"Open it on the computer of QA Bot: {link}/run/{run.id}"]
    return f"QA Bot: {project.name}: {words}", "\n".join(lines)


# ---------------------------------------------------------------- sending

def _telegram(token: str, method: str, data: dict[str, Any]) -> Any:
    if not _TOKEN.fullmatch(token):
        raise MessageError("This is not a Telegram bot token. BotFather gives one like 123456789:AA….")
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", json.dumps(data).encode(),  # noqa: S310 - a fixed https address
                                     {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as answer:  # noqa: S310
            return json.loads(answer.read(1_000_000)).get("result")
    except urllib.error.HTTPError as err:
        why = {401: "Telegram does not know this bot token.", 404: "Telegram does not know this bot token.",
               400: "Telegram does not know the chat. Press Start in the chat with your bot, then save again.",
               403: "The bot may not write to you. Press Start in the chat with your bot."}.get(err.code, f"Telegram answered with status {err.code}.")
        raise MessageError(why) from None
    except (OSError, ValueError):
        raise MessageError("Telegram could not be reached. Is this computer on the internet?") from None


def find_chat(token: str) -> tuple[str, str]:
    """(id, name) of the newest private chat with the bot: the owner writes to it once."""
    for update in reversed(_telegram(token, "getUpdates", {"allowed_updates": ["message"]}) or []):
        chat = (update.get("message") or {}).get("chat") or {}
        if chat.get("type") == "private":
            name = " ".join(str(chat[k]) for k in ("first_name", "last_name") if chat.get(k)) or str(chat.get("username") or "you")
            return str(chat["id"]), name[:60]
    raise MessageError("Nobody wrote to the bot yet. Open the chat with your bot in Telegram, press Start, then save again.")


def check_email(settings: Settings) -> None:
    if not _HOST.fullmatch(settings.host):
        raise MessageError("The mail server needs a name like smtp.gmail.com.")
    if settings.port not in (465, 587):
        raise MessageError("Use port 465 or 587: QA Bot sends mail only over an encrypted connection.")
    if not _ADDRESS.fullmatch(settings.to) or not _ADDRESS.fullmatch(settings.user):
        raise MessageError("The user name and the receiver must be email addresses.")


def _email(settings: Settings, subject: str, text: str) -> None:
    check_email(settings)
    mail = EmailMessage()
    mail["From"], mail["To"], mail["Subject"] = settings.user, settings.to, " ".join(subject.split())
    mail.set_content(text)
    safe = ssl.create_default_context()
    try:
        if settings.port == 465:
            server: smtplib.SMTP = smtplib.SMTP_SSL(settings.host, 465, timeout=TIMEOUT_S, context=safe)
        else:
            server = smtplib.SMTP(settings.host, 587, timeout=TIMEOUT_S)
        with server:
            if settings.port == 587:
                server.starttls(context=safe)
            server.login(settings.user, settings.password)
            server.send_message(mail)
    except smtplib.SMTPAuthenticationError:
        raise MessageError("The mail server refused the user name or password. Gmail needs an app password, not your normal one.") from None
    except smtplib.SMTPException as err:
        raise MessageError(f"The mail server did not take the message ({type(err).__name__}).") from None
    except OSError:
        raise MessageError(f"The mail server {settings.host} could not be reached.") from None


def send(settings: Settings, subject: str, text: str) -> list[str]:
    """Send it everywhere that is set up. Returns the problems, one sentence each."""
    ways: list[Callable[[], Any]] = []
    if settings.token and settings.chat:
        ways.append(lambda: _telegram(settings.token, "sendMessage", {"chat_id": settings.chat, "text": f"{subject}\n\n{text}"[:4000],
                                                                      "disable_web_page_preview": True}))
    if settings.host and settings.to:
        ways.append(lambda: _email(settings, subject, text))
    problems = []
    for way in ways:
        try:
            way()
        except MessageError as err:
            problems.append(str(err))
    return problems


def after_run(studio: Studio, run_id: int, link: str = "") -> None:
    """Tell the owner about a run that ended, when they asked for it. A run that the owner stopped is no news."""
    settings, run = load(studio), studio.run(run_id)
    if not settings.on or run.state not in ("done", "failed"):
        return
    if settings.when != "all" and not (run.auto and (settings.when == "auto" or is_problem(run, studio.counts(run.id)))):
        return
    problems = send(settings, *text_of(studio, run, link))
    studio.say(run.project_id, "fail" if problems else "done", f"The message about run {run.number} was not sent: {' '.join(problems)}" if problems
               else f"A message about run {run.number} was sent.", run_id)
