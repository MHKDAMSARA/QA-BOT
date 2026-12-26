"""The pages behind the login of a web app, read and tested with the test account.

It works only when the owner gave a test account and said that QA Bot may send the forms
of the app (a login sends a form). The login is one step, ``login``, in front of every case
of such a page. It holds the address and the fields of the login form; the password itself
is never in it.

One login is used for many cases: its cookies and stored data are kept in memory during the
run, and put back for each case. Many apps lock an account after too many logins. When the
app has ended the session, QA Bot logs in again.
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
from collections.abc import Callable
from typing import Any

from qa.studio import plan
from qa.studio.browse import Browse, StepProblem
from qa.studio.explore import explore, normal

MAX_PAGES = 10
LOGIN_WAIT_S = 5.0
RETRY_S = 5.0


class LoginProblem(Exception):
    """The test account could not log in. One sentence."""


def login_step(pages: list[dict[str, Any]], login: tuple[str, str]) -> dict[str, Any] | None:
    """The step that logs in, from the first login form of the app."""
    for page in pages:
        for form in page.get("forms") or []:
            fields = [f for f in form.get("fields") or [] if f.get("sel")]
            if not form.get("submit") or plan.form_name(form, page) != "Login":
                continue
            steps, _data = plan.fill_steps(fields, login=login)
            steps.append({"do": "click", "sel": form["submit"]["sel"], "what": form["submit"].get("text") or "Log in"})
            shown = [str(f["sel"]) for f in fields if f.get("type") not in ("checkbox", "radio")]
            return {"do": "login", "url": str(page["url"]), "steps": steps, "shown": shown}
    return None


def login_shown(browse: Browse, step: dict[str, Any]) -> bool:
    """The login form is on the page: nobody is logged in."""
    for left in (2, 1, 0):
        try:
            return bool(browse.evaluate(
                "(" + json.dumps(step["shown"]) + ").every(s => { const e = document.querySelector(s); return !!e && e.offsetParent !== null; })"))
        except StepProblem:  # the page moves at this moment: ask the next one
            if not left:
                raise
            browse.wait_until_quiet()
    return False


def log_in(browse: Browse, step: dict[str, Any], secret: str) -> dict[str, Any]:
    """Log in like a user. Returns the session (see Browse.session)."""
    try:
        browse.goto(str(step["url"]))
        browse.wait_until_quiet()
        for part in step["steps"]:
            action = part["do"]
            if action == "secret":
                browse.fill(part["sel"], secret)
            elif action == "fill":
                browse.fill(part["sel"], str(part.get("value", "")))
            elif action == "choose":
                browse.choose(part["sel"], str(part.get("value", "")))
            else:
                browse.click(part["sel"])
        end = time.monotonic() + LOGIN_WAIT_S
        while login_shown(browse, step):
            if time.monotonic() > end:
                raise LoginProblem("The login form is still on the page after logging in with the test account.")
            browse.cdp.collect(0.3)
    except StepProblem as problem:
        raise LoginProblem(f"The login with the test account could not be done: {problem}") from None
    return browse.session()


def _looks(page: dict[str, Any]) -> tuple[Any, ...]:
    return (page.get("title"), tuple(page.get("headings") or []), tuple(str(f.get("sel")) for f in page.get("forms") or []),
            str(page.get("summary") or "")[:300])


def _route_name(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    path = (parts.fragment.lstrip("!") or parts.path).split("?")[0].strip("/")
    words = " ".join(piece for piece in path.split("/")[-2:] if piece)
    return re.sub(r"[-_\s]+", " ", words).strip().capitalize()[:40] or "Start page"


def name_pages(pages: list[dict[str, Any]], public: list[dict[str, Any]]) -> None:
    """Every page behind the login gets its own name. Script apps often have one title for all of their pages."""
    titles = [plan.page_name(p) for p in pages]
    taken = {plan.page_name(p) for p in public}
    for page, title in zip(pages, titles, strict=True):
        name = title if titles.count(title) == 1 and title not in taken else _route_name(str(page["url"]))
        if name in taken:
            name = f"{name} (logged in)"
        base, n = name, 2
        while name in taken:
            name, n = f"{base} {n}", n + 1
        taken.add(name)
        page["name"] = name


def explore_inside(browse: Browse, start_url: str, public: list[dict[str, Any]], login: tuple[str, str], *,
                   max_pages: int = MAX_PAGES, say: Callable[[str], None] = lambda _text: None) -> list[dict[str, Any]] | None:
    """Log in, then read the pages that a visitor does not see. Each one carries its ``login`` step.

    None: the login did not work now. That does not say that the pages are gone."""
    step = login_step(public, login)
    if step is None:
        say("No login form was found, so the test account was not used.")
        return []
    say("Logging in with the test account, to read the pages behind the login.")
    browse.use_device("desktop")
    for left in (1, 0):
        browse.fresh()
        try:
            log_in(browse, step, login[1])
            break
        except LoginProblem as problem:
            if not left:
                say(f"The pages behind the login were not read. {problem}")
                return None
            browse.cdp.collect(RETRY_S)  # a slow or busy app gets a second try
    landed = normal(str(browse.state().get("url") or start_url))
    before = {normal(str(p["url"])): _looks(p) for p in public}
    lost: list[str] = []

    def wanted(page: dict[str, Any]) -> bool:
        url = normal(str(page["url"]))
        if login_shown(browse, step):
            if url not in before or url == landed:  # the landed page did not show it a moment ago
                lost.append(url)
            return False
        return before.get(url) != _looks(page)  # the same for a visitor: it is tested already

    pages = explore(browse, start_url, max_pages=max_pages, say=say, first=[landed], keep=wanted, inside=True)
    if not pages:
        say("The app asks for the login again when a page is opened by its address, so the pages behind the login cannot be tested."
            if lost else "The login works, but no other page was found behind it.")
    name_pages(pages, public)
    for page in pages:
        page["login"] = step
    return pages
