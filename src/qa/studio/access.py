"""Who sees what: the pages of one user, opened by a second user.

QA Bot reads the app with the main test account. Then the second account opens each of those pages by its address, also the
ones that its menu does not offer, and asks for the data that a refused page had loaded. What QA Bot cannot know is what
the second user is allowed to see: that is a decision of the owner, made on the page "Who sees what".

- A page that is refused now gets a test by itself: it must stay refused.
- A page that both see is only listed, until the owner says "Must not see". Then it gets a test, and that test fails.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from typing import Any

from qa.studio.browse import Browse, StepProblem
from qa.studio.db import Seen, Studio
from qa.studio.explore import normal, same_app, worth_opening
from qa.studio.inside import LoginProblem, log_in, login_shown, login_step
from qa.studio.plan import Draft, says_not_found

OTHER = "other"  # the mark of the second account in a login step
LOGIN = "The login form is shown."
MAX_MARKS = 40
MIN_MARKS = 4
SAME = 0.6  # this share of the main user's words is the same page
MAYBE = 0.3  # in a test: enough, when nothing on the page refuses the user
MAX_DATA = 12  # data addresses that are looked at for one page
_WORD = re.compile(r"[^\W_]{3,}")
_DENIED = re.compile(r"\b(?:no access|access denied|forbidden|not allowed|no permission|permission denied|not authori[sz]ed|unauthori[sz]ed|"
                     r"insufficient (?:role|rights|permissions?)|(?:do not|don.t) have (?:access|permission|the rights?))\b", re.I)
_READ_JS = """(async (url) => { try {
  const answer = await fetch(url, {credentials: 'same-origin', cache: 'no-store', headers: {accept: 'application/json, text/plain, */*'}});
  return JSON.stringify({status: answer.redirected && !answer.url.startsWith(location.origin) ? 0 : answer.status, text: (await answer.text()).slice(0, 60000)});
} catch (e) { return JSON.stringify({status: 0, text: ''}); } })"""


def words(text: str) -> set[str]:
    """The words of a text, as short hashes: they are compared and saved, and the data of the app is not."""
    return {hashlib.sha256(w.lower().encode()).hexdigest()[:12] for w in _WORD.findall(text)}


def _values(data: Any) -> Iterable[str]:
    if isinstance(data, dict):
        for value in data.values():
            yield from _values(value)
    elif isinstance(data, list):
        for value in data:
            yield from _values(value)
    elif isinstance(data, (str, float)) or (isinstance(data, int) and not isinstance(data, bool) and data > 99):
        yield str(data)


def data_words(text: str) -> set[str]:
    """The words of an answer. Of JSON only the values: the names of the fields are the same for every user."""
    try:
        return words(" ".join(_values(json.loads(text))))
    except (ValueError, RecursionError):
        return words(text)


def marks(texts: list[set[str]], user: str) -> list[list[str]]:
    """For each text the words that tell it from the others (not the menu, not the name of the user)."""
    count = Counter(w for text in texts for w in text)
    common = {w for w, n in count.items() if len(texts) >= 4 and n > len(texts) / 2} | words(user)
    return [sorted(text - common, key=lambda w: (count[w], w))[:MAX_MARKS] for text in texts]


def share(wanted: list[str], found: set[str]) -> float:
    return sum(w in found for w in wanted) / len(wanted) if wanted else 0.0


def refusal(browse: Browse, step: dict[str, Any], url: str, state: dict[str, Any], menu: Collection[str] | None = None) -> str:
    """Why this user does not get the page, in words. Empty: nothing on it says so.

    ``menu``: the data that every page asks for. With it, half of the other data must be refused; without it, any."""
    if login_shown(browse, step):
        return LOGIN
    traffic = browse.traffic
    status = traffic.documents[-1][1] if traffic.documents else 200
    if status >= 400:
        return f"The page answers with status {status}."
    heading = str(browse.evaluate("((e) => e ? e.innerText.trim() : '')([...document.querySelectorAll('h1, h2')].find(e => e.offsetParent !== null))") or "")
    if says_not_found(heading):
        return f"The page says “{heading[:60]}”."
    if denied := _DENIED.search(str(state.get("text", ""))):
        return f"The page says “{denied[0]}”."
    if normal(str(state.get("url", ""))) != normal(url):
        return "Another page opens instead."
    own = [status for answer, status in traffic.answers if answer.startswith("GET ") and answer not in (menu or ())
           and answer.removeprefix("GET ") not in {address for address, _status in traffic.documents}]
    refused = [status for status in own if status in (401, 403, 404)]
    return f"The app refuses the data of the page (status {refused[0]})." if refused and (menu is None or len(refused) * 2 >= len(own)) else ""


def read(browse: Browse, url: str) -> tuple[int, str]:
    """The answer for an address, asked by the page as the user who is logged in now."""
    try:
        answer = json.loads(str(browse.evaluate(f"{_READ_JS}({json.dumps(url)})")))
    except (StepProblem, ValueError):  # the page moved to another one at this moment
        return 0, ""
    return int(answer["status"]), str(answer["text"])


def data_of(page: dict[str, Any], start: str) -> list[str]:
    return [u for u in dict.fromkeys(page.get("data") or []) if same_app(u, start) and worth_opening(u, "", start, inside=True)][:MAX_DATA]


def compare(browse: Browse, start: str, public: list[dict[str, Any]], pages: list[dict[str, Any]], main_user: str, other: tuple[str, str],
            say: Callable[[str], None] = lambda _text: None) -> list[Seen] | None:
    """Open every page of the main user as the second user. The browser is still logged in as the main user.

    None: it could not be compared, so what was known before stays.
    """
    step = login_step(public, other)
    if step is None or not pages:
        return None
    say(f"Comparing what {main_user} and {other[0]} can see.")
    bodies: dict[str, set[str]] = {}
    asked = list(dict.fromkeys(u for page in pages for u in data_of(page, start)))
    for url in asked:
        status, text = read(browse, url)
        if status == 200 and text:
            bodies[url] = data_words(text)
    if asked and not bodies:
        say("The app gives its data only to its own scripts, so the data behind a refused page cannot be compared, only the pages.")
    data_marks = dict(zip(bodies, marks(list(bodies.values()), main_user), strict=True))
    page_marks = marks([words(" ".join([*(p.get("headings") or []), str(p.get("summary") or "")])) for p in pages], main_user)
    browse.use_device("desktop")
    browse.fresh()
    browse.clear_cache()  # a file kept for the main user is no answer to the second one
    browse.mark()
    try:
        log_in(browse, step, other[1])
    except LoginProblem as problem:
        say(f"The second account was not compared. {problem}")
        return None
    browse.wait_until_quiet()
    menu = {answer for answer, _status in browse.traffic.answers}  # what every page asks for
    usual = _got(browse)
    found: list[Seen] = []
    got: list[set[str]] = []
    outside = 0
    for page, wanted in zip(pages, page_marks, strict=True):
        url, name = str(page["url"]), str(page.get("name") or page["url"])
        browse.mark()
        try:
            browse.goto(url)
            browse.wait_until_quiet()
            state = browse.state()
            why = refusal(browse, step, url, state, menu)
        except StepProblem as problem:
            found.append(Seen(url, name, "unknown", str(problem), wanted))
            got.append(set())
            continue
        login = why == LOGIN
        outside += login
        same = share(wanted, words(str(state.get("text", ""))))
        if len(wanted) >= MIN_MARKS and same >= SAME and not login:
            kind, why = "shown", "Both users see the same content."
        elif why:
            kind = "refused"
        elif len(wanted) < MIN_MARKS:
            kind, why = "unknown", "The page has too few words of its own to compare."
        else:
            kind, why = "own", "The second user gets other content here."
        found.append(Seen(url, name, kind, why, wanted))
        got.append(set() if kind == "refused" else _got(browse))
    if outside == len(pages):
        say("The app asks the second user for the login again on every page, so the two users cannot be compared.")
        return None
    pages_with = Counter(url for urls in got for url in urls)
    for seen, page, mine in zip(found, pages, got, strict=True):
        for url in data_of(page, start):
            # What this user gets on the start page or on another page of their own is no secret of this page.
            if url in usual or pages_with[url] > (url in mine) or len(data_marks.get(url, [])) < MIN_MARKS:
                continue
            status, text = read(browse, url)
            seen.data.append({"url": url, "marks": data_marks[url], "status": status,
                              "got": status == 200 and share(data_marks[url], data_words(text)) >= SAME})
        if seen.state == "own" and seen.data and all(d["status"] in (401, 403) for d in seen.data):
            seen.state, seen.reason = "refused", f"The app refuses the data of the page (status {seen.data[0]['status']})."
        if seen.state == "refused" and any(d["got"] for d in seen.data):
            seen.state, seen.reason = "leak", "The page is refused, but the app gives its data to the second user."
    count = Counter(s.state for s in found)
    say(f"{other[0]} gets {count['shown']} of {len(found)} pages with the same content, and {count['refused'] + count['leak']} are refused"
        + (f" ({count['leak']} of those give their data anyway)" if count["leak"] else "") + ". See “Who sees what”.")
    return found


def _got(browse: Browse) -> set[str]:
    return {answer.removeprefix("GET ") for answer, status in browse.traffic.answers if answer.startswith("GET ") and status == 200}


def drafts(rows: list[Seen], public: list[dict[str, Any]], other: tuple[str, str]) -> list[Draft]:
    """The test cases: what the owner calls private, and what is refused today."""
    step = login_step(public, other)
    if step is None:
        return []
    found = []
    for row in rows:
        private = row.decision == "private"
        if not private and not (row.decision == "" and row.state == "refused"):
            continue
        found.append(Draft(row.name, f"The second user cannot see {row.name}", "permission", "high", row.url,
                           [{**step, "as": OTHER}, {"do": "open", "url": row.url}],
                           [{"check": "private", "url": row.url, "marks": row.marks, "data": row.data, "refused": row.state in ("refused", "leak")}],
                           f"The second user ({other[0]}) does not get this page or its data.", f"Logged in as {other[0]}", source="access"))
    return found


def check(browse: Browse, step: dict[str, Any], wanted: dict[str, Any], state: dict[str, Any]) -> tuple[bool, str]:
    """The test: (passed, the actual result in words)."""
    url, page_marks = str(wanted["url"]), [str(m) for m in wanted.get("marks") or []]
    why = refusal(browse, step, url, state)
    same = share(page_marks, words(str(state.get("text", ""))))
    if why != LOGIN and len(page_marks) >= MIN_MARKS and same >= (MAYBE if not why else SAME):
        return False, "The second user can open this page and sees what the main user sees."
    refused = 0
    for data in wanted.get("data") or []:
        status, text = read(browse, str(data["url"]))
        refused = refused or (status if status in (401, 403) else 0)
        closed = data.get("status") in (401, 403, 404)  # it was refused, so an answer with less of the same is a change too
        if status == 200 and share([str(m) for m in data["marks"]], data_words(text)) >= (MAYBE if closed else SAME):
            return False, f"The page is refused, but the app gives its data to the second user: {urllib.parse.urlsplit(str(data['url'])).path}"
    if not why and refused:  # some pages show an empty frame, and do not even ask for data that this user may not have
        why = f"The app refuses the data of the page (status {refused})."
    if not why and (wanted.get("refused") or len(page_marks) < MIN_MARKS):
        return False, "The app does not refuse this page to the second user" + (" any more." if wanted.get("refused") else ".")
    return True, why or "The second user gets other content here."


def write_cases(studio: Studio, project_id: int, save: Callable[[Studio, int, Draft], tuple[Any, bool]]) -> int:
    """Write the permission tests again: after reading the app, and after a decision of the owner."""
    project = studio.project(project_id)
    found: list[Draft] = []
    if project.other_user and project.may_change:
        found = drafts(studio.access(project_id), [snap for _url, _title, snap in studio.pages(project_id)], (project.other_user, ""))
    kept = {save(studio, project_id, draft)[0].id for draft in found}
    studio.retire_cases(project_id, "access", kept)
    return len(kept)
