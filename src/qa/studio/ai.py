"""Test cases from the local model, for the journeys that the owner described.

The model gets the description of the app and, for one page, a numbered list of
its fields and buttons. It answers in a fixed JSON form: steps that name an element
by its number, and checks from a short list with fixed meanings. Code checks every
answer: an unknown element, action or check drops the case. The model never sees
the test password, and its cases run with the same rules as every other case. So it
cannot write a login that works: only the fixed rules write that case, with the test account.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from qa.llm import LlmClient, LlmError
from qa.studio import plan
from qa.studio.db import Project, Studio
from qa.studio.worker import save_draft

PROMPT_VERSION = "studio.plan/3"
LONG = re.compile(r"^LONG:(\d{1,4})$")
MAX_PAGES = 3
MAX_OUTPUT_TOKENS = 1000  # three cases need about 400; a small model sometimes writes more steps than it needs
SYSTEM = (
    "You are a senior QA engineer. You write test cases for one page of a web app. "
    "Use only the numbered elements of the page. Write cases for the journeys in the description: "
    "the normal way, wrong inputs and limits. Do not repeat the cases that exist already. "
    "Answer only with JSON in the given form."
)


class AiStep(BaseModel):
    do: Literal["fill", "choose", "tick", "click"]
    element: int
    value: str = Field(default="", max_length=200)


class AiCheck(BaseModel):
    check: Literal["text_visible", "text_absent", "url_contains", "accepted", "rejected"]
    text: str = Field(default="", max_length=80)


class AiCase(BaseModel):
    title: str = Field(max_length=90)
    kind: Literal["positive", "negative", "boundary"]
    priority: Literal["high", "medium", "low"]
    steps: list[AiStep] = Field(max_length=10)
    checks: list[AiCheck] = Field(min_length=1, max_length=3)
    expected: str = Field(max_length=200)


class AiPlan(BaseModel):
    cases: list[AiCase] = Field(max_length=3)


def elements(page: dict[str, Any]) -> list[dict[str, Any]]:
    """The fields and buttons of a page, numbered from 1."""
    found: list[dict[str, Any]] = []
    for form in page.get("forms") or []:
        name = plan.form_name(form, page)
        if plan.risky_form(form, page):
            continue
        login, reset = name == "Login", plan.asks_for_a_reset(form, page)
        for f in form.get("fields") or []:
            found.append({"kind": "field", "form": name, "method": form.get("method"), **f, "login": login, "reset": reset})
        if form.get("submit"):
            found.append({"kind": "submit", "form": name, "method": form.get("method"), "sel": form["submit"]["sel"],
                          "label": form["submit"].get("text") or "Send", "login": login, "reset": reset})
    loose = page.get("loose") or []
    login = plan.form_name({"fields": loose}, page) == "Login"  # a login without a form element, as in many script apps
    for f in loose:
        found.append({"kind": "field", "form": "", "method": "", **f, "login": login})
    for b in page.get("buttons") or []:
        if plan.risky(page, str(b.get("text") or "")):
            continue
        found.append({"kind": "button", "form": "", "method": "", "sel": b["sel"], "label": b.get("text") or "button"})
    return [e for e in found if e.get("type") != "slider" and not e.get("readonly")][:40]


def describe_element(n: int, e: dict[str, Any]) -> str:
    if e["kind"] == "field":
        extra = [e.get("type") or e.get("tag")]
        if e.get("required"):
            extra.append("required")
        if e.get("maxlength"):
            extra.append(f"at most {e['maxlength']} characters")
        if e.get("options"):
            extra.append("choices: " + ", ".join(str(o) for o in e["options"][:8]))
        where = f" in the form {e['form']}" if e.get("form") else ""
        return f"{n}. field “{plan.field_label(e)}”{where} ({', '.join(x for x in extra if x)})"
    return f"{n}. button “{e.get('label', '')}”" + (f" (sends the form {e['form']})" if e["kind"] == "submit" else "")


def prompt(project: Project, page: dict[str, Any], items: list[dict[str, Any]], existing: list[str]) -> str:
    lines = [
        f"App: {project.name}",
        f"What the app does: {project.description or 'not given'}",
        f"Page: {page.get('title') or ''} ({page.get('url')})",
        "Headings: " + "; ".join((page.get("headings") or [])[:8]),
        "Text of the page: " + str(page.get("summary") or "")[:500],
        "Elements:",
        *[describe_element(n, e) for n, e in enumerate(items, start=1)],
        "Cases that exist already (do not repeat them):",
        *[f"- {title}" for title in existing[:25]],
        "Write up to 3 new test cases for this page. The title says what is tested. Each step uses one element number:",
        "fill a field, then click the button once, as the last step. Never fill a button.",
        "Checks: accepted (the form takes the data) or rejected (the form refuses the data). The tool finds the error",
        "messages itself, so do not guess the words of a message. Use text_visible only for a text that is on the page now.",
        "For a long text, write the value LONG:300 (a text of 300 characters).",
    ]
    if any(e.get("login") for e in items):
        lines.append("You do not know a user name or password that works. For the login, write only cases that must be rejected.")
    return "\n".join(lines)


def to_draft(case: AiCase, page: dict[str, Any], items: list[dict[str, Any]], feature: str) -> plan.Draft | None:
    """The case as a draft with selectors, or None when it uses something that is not there."""
    if any(not 1 <= step.element <= len(items) for step in case.steps):
        return None  # also a step that is left out below: the checks of this case read its element
    steps: list[dict[str, Any]] = plan.opening(page)
    before = len(steps)
    too_long: dict[str, Any] | None = None
    cut = 0
    data: list[str] = []
    sends = False
    for step in case.steps:
        e = items[step.element - 1]
        label = plan.field_label(e) if e["kind"] == "field" else str(e.get("label") or "the button")
        if (step.do == "click" and e.get("type") != "combobox") or (step.do == "fill" and e["kind"] != "field"):  # a small model "fills" a button to press it
            if e["kind"] == "field" and e.get("type") not in ("checkbox", "radio"):
                continue  # a click into a text field changes nothing
            steps.append({"do": "click", "sel": e["sel"], "what": label})
            sends = sends or e["kind"] != "submit" or e.get("method") != "get"
            if e["kind"] == "submit":
                break  # the form is sent: a step after it would work on another page
        elif e["kind"] == "field" and (e.get("type") == "combobox" or e.get("popup")):  # its choices are known only when it is open
            steps.append({"do": "pick", "sel": e["sel"], "field": label})
            data.append(f"{label} = the first choice")
        elif step.do == "fill":
            if e["kind"] != "field" or e.get("tag") == "select" or e.get("type") in ("checkbox", "radio"):
                return None
            long = LONG.match(step.value.strip())
            value = "A" * min(5000, int(long[1])) if long else step.value
            steps.append({"do": "fill", "sel": e["sel"], "value": value, "field": label})
            data.append(f"{label} = {plan._short(value) or '(empty)'}")
            if e.get("maxlength") and len(value) > int(e["maxlength"]) and too_long is None:
                too_long = {"check": "max_length", "sel": e["sel"], "max": int(e["maxlength"]), "field": label}
                cut = len(steps)  # the length is checked right after typing, on this page
        elif step.do == "choose":
            if e.get("tag") != "select" or step.value not in (e.get("options") or []):
                return None
            steps.append({"do": "choose", "sel": e["sel"], "value": step.value, "field": label})
            data.append(f"{label} = {step.value}")
        elif step.do == "tick":
            if e.get("type") not in ("checkbox", "radio"):
                return None
            steps.append({"do": "tick", "sel": e["sel"], "field": label})
    if too_long is not None:
        steps, sends = steps[:cut], False
    clicks = any(s["do"] == "click" for s in steps)
    pressed = {str(s.get("what") or "").strip().lower() for s in steps if s["do"] == "click"}
    seen_text = str(page.get("summary") or "").lower()
    checks: list[dict[str, Any]] = []
    if too_long is not None:
        # The browser cuts a value that is longer than the limit of the field; keeping the limit is right.
        checks.append(too_long)
    for check in [] if too_long is not None else case.checks:
        if check.check in ("accepted", "rejected"):
            if not clicks:
                return None
            wanted = {"check": check.check}
        elif check.check == "text_visible" and check.text.strip().lower() in pressed:
            continue  # a button may well go away when it is pressed ("Mark all as read")
        elif check.check == "text_visible" and clicks and check.text.strip().lower() not in seen_text:
            # A guessed message: the result is decided by the fixed meaning, not by the words.
            wanted = {"check": "rejected" if case.kind in ("negative", "boundary") else "accepted"}
        elif check.text.strip() and (check.check != "text_visible" or check.text.strip().lower() in seen_text):
            wanted = {"check": check.check, "text": check.text.strip()}
        else:
            continue
        if wanted not in checks:
            checks.append(wanted)
    if not checks or len(steps) <= before:
        return None
    if page.get("login") and {"check": "accepted"} in checks and any(plan.names_a_person(items[s.element - 1]) for s in case.steps if s.do == "fill"):
        return None  # the model knows no other user of the app
    title = re.sub(r"\s+", " ", case.title).strip()
    return plan.Draft(feature, title, case.kind, case.priority, str(page["url"]), steps, checks, case.expected.strip(),
                      "; ".join(data), changes_data=sends, source="ai")


def guesses_a_login(case: AiCase, draft: plan.Draft, items: list[dict[str, Any]]) -> bool:
    """The case sends a login and does not expect a refusal. The model knows no account, so it made one up:
    the app rightly refuses it, and that would be reported as a bug."""
    sends = any(step["do"] == "click" for step in draft.steps)
    on_login = any(items[step.element - 1].get("login") for step in case.steps)
    return sends and on_login and (case.kind == "positive" or {"check": "rejected"} not in draft.checks)


def wants_a_reset_refused(case: AiCase, draft: plan.Draft, items: list[dict[str, Any]]) -> bool:
    """The case expects that a "forgot your password" form refuses a name. A safe form does not say that."""
    typed = [step for step in draft.steps if step["do"] == "fill"]
    return ({"check": "rejected"} in draft.checks and any(items[step.element - 1].get("reset") for step in case.steps)
            and bool(typed) and all(str(step["value"]).strip() for step in typed))


def similar(a: str, b: str) -> bool:
    """Two titles that say nearly the same (the model repeats a case in other words)."""
    stop = {"a", "an", "the", "is", "with", "and", "of", "in", "on", "to", "form"}
    x = {w for w in re.findall(r"[a-z0-9]+", a.lower()) if w not in stop}
    y = {w for w in re.findall(r"[a-z0-9]+", b.lower()) if w not in stop}
    synonyms = {"invalid": "wrong", "incorrect": "wrong", "bad": "wrong", "blank": "empty", "missing": "empty"}
    x, y = {synonyms.get(w, w) for w in x}, {synonyms.get(w, w) for w in y}
    return bool(x and y) and len(x & y) / len(x | y) >= 0.6


def make_planner(client: LlmClient):  # noqa: ANN201 - a Planner (see qa.studio.worker)
    def ai_plan(studio: Studio, project: Project, pages: list[dict[str, Any]]) -> int:
        added = 0
        kept: set[int] = set()
        useful = [p for p in pages if elements(p)]
        useful = [p for p in useful if not p.get("login")][:MAX_PAGES] + [p for p in useful if p.get("login")][:MAX_PAGES]
        for page in useful:
            items = elements(page)
            existing = [c.title for c in studio.cases(project.id) if c.page_url == page["url"] and c.source != "ai"]
            known = [c.title for c in studio.cases(project.id) if c.source != "ai" or c.id in kept]
            studio.say(project.id, "plan", f"The AI model reads “{page.get('name') or page.get('title') or page['url']}” ({len(items)} fields and buttons)…")
            try:
                answer, _raw = client.ask_json("studio-plan", PROMPT_VERSION, SYSTEM, prompt(project, page, items, existing), AiPlan,
                                               max_output_tokens=MAX_OUTPUT_TOKENS)
            except LlmError as err:  # one page without an answer does not stop the others, and keeps the cases it had
                studio.say(project.id, "fail", f"The model wrote no cases for “{page.get('title') or page['url']}”: {err}")
                kept |= {c.id for c in studio.cases(project.id) if c.source == "ai" and c.page_url == page["url"]}
                continue
            feature = plan.page_name(page)
            for case in answer.cases:
                draft = to_draft(case, page, items, feature)
                if draft is not None and any(similar(draft.title, title) for title in known):
                    studio.say(project.id, "plan", f"A case of the model was dropped: it repeats a case that exists ({draft.title[:60]}).")
                    continue
                if draft is None:
                    studio.say(project.id, "plan", f"A case of the model was dropped: it used something that is not on the page ({case.title[:60]}).")
                    continue
                if guesses_a_login(case, draft, items):
                    studio.say(project.id, "plan", f"A case of the model was dropped: it logs in with an account that the model made up ({draft.title[:60]}).")
                    continue
                if wants_a_reset_refused(case, draft, items):
                    studio.say(project.id, "plan", f"A case of the model was dropped: a safe reset form does not say who has an account ({draft.title[:60]}).")
                    continue
                case, _new = save_draft(studio, project.id, draft)
                kept.add(case.id)
                known.append(draft.title)
                added += 1
        studio.retire_cases(project.id, "ai", kept)
        return added

    return ai_plan
