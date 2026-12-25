"""Explore an app: open the start page and the pages it links to on the same site.

Exploring only reads: it opens pages like a visitor (GET), it never clicks a button
or sends a form. Links that look like they change something (log out, delete) and
files (PDF, ZIP, pictures) are not opened.
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Callable, Sequence
from typing import Any

from qa.studio.browse import SKIP_WORDS, Browse, StepProblem

MAX_PAGES = 8
# With an account a plain link can do more ("Approve", "Revoke").
_SKIP_INSIDE = re.compile(r"\b(?:deactivate|disable|revoke|approve|reject|archive|restore|log ?out|sign ?out)\b", re.I)
_FILES = re.compile(r"\.(pdf|zip|gz|tar|rar|7z|exe|msi|dmg|apk|jpg|jpeg|png|gif|webp|svg|mp4|mp3|avi|mov|docx?|xlsx?|pptx?|csv)$", re.I)


def same_app(url: str, start: str) -> bool:
    a, b = urllib.parse.urlsplit(url), urllib.parse.urlsplit(start)
    return a.scheme in ("http", "https") and (a.hostname or "").lower() == (b.hostname or "").lower() and a.port == b.port


def normal(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    path = parts.path or "/"
    # "#/orders" is a page of its own in many script apps; "#top" is only a place on the page.
    route = parts.fragment if parts.fragment.startswith(("/", "!/")) and parts.fragment != "/" else ""
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc.lower(), path, parts.query, route))


def worth_opening(url: str, text: str, start: str, *, inside: bool = False) -> bool:
    if not same_app(url, start):
        return False
    parts = urllib.parse.urlsplit(url)
    path = parts.path
    words = (path, parts.fragment, text or "")
    if _FILES.search(path) or any(SKIP_WORDS.search(w) for w in words):
        return False
    if inside and (SKIP_WORDS.search(parts.query) or any(_SKIP_INSIDE.search(w) for w in (*words, parts.query))):
        return False
    return True


def explore(browse: Browse, start_url: str, *, max_pages: int = MAX_PAGES,
            say: Callable[[str], None] = lambda _text: None, first: Sequence[str] = (),
            keep: Callable[[dict[str, Any]], bool] | None = None, inside: bool = False) -> list[dict[str, Any]]:
    """The pages of the app, as snapshots (see qa.studio.browse.SNAPSHOT_JS).

    ``first``: pages to open before the start page. ``keep``: says no to a page that is not wanted (its links are
    still followed). ``inside``: with a login (see qa.studio.inside).

    The first page carries ``not_read``: the pages that were found but not read, because there were too many or they
    did not open.
    """
    browse.use_device("desktop")
    queue = [normal(url) for url in (*first, start_url)]
    visits = 0
    seen: set[str] = set()
    pages: list[dict[str, Any]] = []
    unopened: list[str] = []
    while queue and len(pages) < max_pages and visits < max_pages * 3:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        visits += 1
        browse.mark()
        try:
            browse.goto(url)
            if inside:
                browse.wait_until_quiet()  # these pages ask the server for their data first
            snap = browse.snapshot()
        except StepProblem as problem:
            say(f"Could not read {url}: {problem}")
            unopened.append(url)
            continue
        traffic = browse.mark()
        landed = normal(str(snap.get("url") or url))
        if landed != url and landed in seen:
            continue  # a link that leads to a page that was read already
        seen.add(landed)
        snap["status"] = traffic.documents[-1][1] if traffic.documents else 0
        if snap["status"] >= 400:
            say(f"{url} answers {snap['status']}: it is not read as a page (the link check reports it).")
            continue
        snap["script_errors"] = traffic.script_errors[:10]
        snap["failed"] = traffic.failed[:10]
        opened = {address for address, _status in traffic.documents}
        snap["data"] = [address for address in (answer.removeprefix("GET ") for answer, status in traffic.answers
                                                if answer.startswith("GET ") and status == 200 and len(answer) < 200) if address not in opened][:40]
        wanted = keep is None or keep(snap)
        if wanted:
            pages.append(snap)
        forms = snap.get("forms") or []
        fields = sum(len(form.get("fields") or []) for form in forms) + len(snap.get("loose") or [])
        if wanted:
            say(f"Read “{snap.get('title') or landed}”{f' ({landed})' if inside else ''}: {len(forms)} form{'s' if len(forms) != 1 else ''}, "
                f"{fields} field{'s' if fields != 1 else ''}, {len(snap.get('links') or [])} links")
        for link in snap.get("links") or []:
            href = normal(str(link.get("href", "")))
            if href not in seen and href not in queue and worth_opening(href, str(link.get("text", "")), start_url, inside=inside):
                queue.append(href)
    if pages:
        pages[0]["not_read"] = [*unopened, *(url for url in queue if url not in seen)][:200]
    return pages
