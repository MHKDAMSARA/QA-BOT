"""A real browser for testing an app: open pages, read them, click, type, and take pictures.

It drives Edge, Chrome or Chromium with qa.devtools. Unlike the read-only website
check, the page may load files from other public sites (an app needs its scripts
and fonts). A network guard stops every request to another address of this
machine or of the private network: a tested page cannot reach the hub, the model
server or another service next to it. Only the tested app itself may be local.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import re
import socket
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from qa import devtools
from qa.browsercheck import find_browser

SIZES = {"desktop": (1366, 900), "tablet": (820, 1180), "phone": (390, 844)}
LOAD_TIMEOUT_S = 20.0
SETTLE_S = 0.6
AFTER_ACTION_S = 0.5
QUIET_S = 1.0  # a page that shows nothing new for so long has answered
QUIET_LIMIT_S = 6.0
PICTURE_QUALITY = 70

Resolver = Callable[..., list[Any]]
# With an account a plain link can do more. One list for reading the app, for the link test and for the buttons.
ACTS = r"deactivate|disable|revoke|approve|reject|archive|restore|log ?out|sign ?out"
_ACTS = re.compile(rf"\b(?:{ACTS})\b", re.I)
# Links that look like they change something: they are never opened, not even to see if they work.
SKIP_WORDS = re.compile(r"log-?out|sign-?out|logoff|delete|remove|destroy|unsubscribe|cancel-account|reset", re.I)


def does_something(url: str, text: str, *, inside: bool) -> bool:
    """A link that looks like it changes something, by its address or its text. ``inside``: with a login."""
    parts = urllib.parse.urlsplit(url)
    words = [urllib.parse.unquote(w) for w in (parts.path, parts.fragment, text)] + ([urllib.parse.unquote(parts.query)] if inside else [])
    return any(SKIP_WORDS.search(w) or (inside and _ACTS.search(re.sub(r"[-_+\s]+", " ", w))) for w in words)


class StepProblem(Exception):
    """A step could not be done (the element is missing, hidden or covered). One sentence."""


class NotShown(StepProblem):
    """The element is on the page, but it has no size on this screen."""


class CannotUse(StepProblem):
    """QA Bot does not know how to use this part of the page. That says nothing about the app."""


def _not_global(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    return not ip.is_global


class Guard:
    """Which addresses a tested page may reach."""

    def __init__(self, target_url: str, resolve: Resolver = socket.getaddrinfo) -> None:
        parts = urllib.parse.urlsplit(target_url)
        self.scheme = parts.scheme
        self.host = (parts.hostname or "").lower()
        self.port = parts.port or (443 if parts.scheme == "https" else 80)
        self._resolve = resolve
        self._cache: dict[str, bool] = {}
        self.blocked: list[str] = []

    def is_local(self, host: str) -> bool:
        """True when the name means this machine or the private network."""
        host = host.lower().strip("[]")
        if host in self._cache:
            return self._cache[host]
        if host == "localhost" or host.endswith(".localhost"):
            local = True
        else:
            try:
                ipaddress.ip_address(host)
                local = _not_global(host)
            except ValueError:
                try:
                    found = self._resolve(host, None)
                    local = any(_not_global(str(item[4][0])) for item in found)
                except OSError:
                    local = False  # the browser cannot reach it either
        self._cache[host] = local
        return local

    def allows(self, url: str) -> bool:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https", "ws", "wss"):
            return True  # data:, blob:, about: never leave the browser
        host = (parts.hostname or "").lower()
        try:
            port = parts.port or (443 if parts.scheme in ("https", "wss") else 80)
        except ValueError:
            return False
        if host == self.host and port == self.port:
            return True
        if self.is_local(host):
            self.blocked.append(url[:200])
            return False
        return True


def browser_args(executable: str) -> list[str]:
    return [
        executable,
        "--headless=new",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-sync",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-default-apps",
        "--disable-features=Translate,OptimizationHints,MediaRouter,AutofillServerCommunication",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        "--password-store=basic",
        "--mute-audio",
        "--hide-scrollbars",
    ]


# What a page offers: its forms, fields, buttons and links, with a CSS selector for each.
SNAPSHOT_JS = r"""
(() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const esc = (v) => CSS.escape(v);
  const unique = (sel) => { try { return document.querySelectorAll(sel).length === 1; } catch (e) { return false; } };
  const path = (el) => {
    if (el.id && unique('#' + esc(el.id))) return '#' + esc(el.id);
    const tag = el.tagName.toLowerCase();
    const name = el.getAttribute('name');
    if (name) { const sel = tag + '[name="' + name.replace(/["\\]/g, '\\$&') + '"]'; if (unique(sel)) return sel; }
    const parts = []; let node = el;
    while (node && node.nodeType === 1 && node !== document.documentElement) {
      if (node.id && unique('#' + esc(node.id))) { parts.unshift('#' + esc(node.id)); break; }
      let part = node.tagName.toLowerCase();
      const parent = node.parentElement;
      if (parent) { const same = [...parent.children].filter(c => c.tagName === node.tagName);
        if (same.length > 1) part += ':nth-of-type(' + (same.indexOf(node) + 1) + ')'; }
      parts.unshift(part); node = parent;
    }
    return parts.join(' > ');
  };
  const words = (v) => (v || '').trim().replace(/\s+/g, ' ').slice(0, 80);
  const text = (el) => words(el.innerText || el.value || el.getAttribute('aria-label') || el.title || '');
  const named = (el) => (el.getAttribute('aria-labelledby') || '').split(/\s+/).map(id => (id && document.getElementById(id) || {}).innerText || '').join(' ');
  const labelOf = (el) => (el.labels && el.labels.length) ? words(el.labels[0].innerText)
    : words(el.getAttribute('aria-label') || el.placeholder || named(el) || el.name || el.id || '');
  // Hidden from screen readers and not reached with the Tab key: a helper of the page, not a field for a person.
  const helper = (f) => f.tabIndex < 0 && !!f.closest('[aria-hidden=true]');
  // Fields that a script draws instead of the browser.
  const custom = {'[role=combobox]:not(input):not(select), button[aria-haspopup=listbox]': 'combobox', '[role=slider]:not(input)': 'slider',
    '[role=checkbox]:not(input), [role=switch]:not(input)': 'checkbox', '[contenteditable=""], [contenteditable=true]': 'richtext'};
  const drawn = (el) => { const hit = Object.entries(custom).find(([sel]) => el.matches(sel)); return hit ? hit[1] : ''; };
  const skip = ['hidden', 'submit', 'button', 'reset', 'image', 'file'];
  const field = (f) => ({ sel: path(f), tag: f.tagName.toLowerCase(), type: (f.type || '').toLowerCase(), name: f.name || '',
    label: labelOf(f), required: !!f.required, maxlength: f.maxLength > 0 ? f.maxLength : null,
    minlength: f.minLength > 0 ? f.minLength : null, min: f.min || '', max: f.max || '', pattern: f.pattern || '',
    step: f.getAttribute('step') || '', readonly: !!f.readOnly,
    popup: f.tagName === 'INPUT' && (f.getAttribute('role') === 'combobox' || f.getAttribute('aria-haspopup') === 'listbox'),
    options: f.tagName === 'SELECT' ? [...f.options].slice(0, 20).map(o => o.value) : [] });
  const fieldsOf = (root) => [...root.querySelectorAll('input, select, textarea, ' + Object.keys(custom).join(', '))]
    .filter(f => vis(f) && !helper(f) && (drawn(f) || !skip.includes((f.type || '').toLowerCase())))
    .map(f => drawn(f) ? { sel: path(f), tag: 'custom', type: drawn(f), name: '', label: labelOf(f), required: f.getAttribute('aria-required') === 'true',
      maxlength: null, minlength: null, min: f.getAttribute('aria-valuemin') || '', max: f.getAttribute('aria-valuemax') || '', pattern: '', options: [] } : field(f));
  const forms = [...document.forms].filter(vis).map(fm => {
    const b = [...fm.querySelectorAll('button, input[type=submit], input[type=image]')]
      .find(x => vis(x) && ((x.type || 'submit').toLowerCase() === 'submit' || x.type === 'image'));
    // Without a method and an action a script sends it, and nobody can say how: never call that a harmless "get".
    const how = fm.getAttribute('method') || (fm.getAttribute('action') ? 'get' : 'script');
    return { sel: path(fm), action: fm.action, method: how.toLowerCase(),
      novalidate: fm.noValidate, fields: fieldsOf(fm), submit: b ? { sel: path(b), text: text(b) } : null };
  }).filter(fm => fm.fields.length);
  const loose = fieldsOf(document).filter(f => { const el = document.querySelector(f.sel); return el && !el.form && !el.closest('form'); });
  const buttons = [...document.querySelectorAll('button, [role=button], input[type=button], [role=tab], summary')]
    .filter(b => vis(b) && !b.form && !b.closest('form') && !drawn(b) && !b.disabled && b.getAttribute('aria-disabled') !== 'true' && !helper(b)).slice(0, 30).map(b => ({ sel: path(b), text: text(b) })).filter(b => b.text);
  const links = [...document.querySelectorAll('a[href]')].filter(vis).slice(0, 300)
    .map(a => ({ href: a.href, text: text(a), sel: path(a) }));
  const unlabelled = [...document.querySelectorAll('input, select, textarea')].filter(f => vis(f) && !helper(f)
    && !skip.includes((f.type || '').toLowerCase()) && !(f.labels && f.labels.length)
    && !f.getAttribute('aria-label') && !f.getAttribute('aria-labelledby') && !f.title).map(path).slice(0, 20);
  const noAlt = [...document.images].filter(i => vis(i) && !i.hasAttribute('alt')).map(i => i.currentSrc || i.src).slice(0, 20);
  return JSON.stringify({ url: location.href, title: document.title,
    headings: [...document.querySelectorAll('h1, h2, h3')].filter(vis).slice(0, 12).map(text).filter(Boolean),
    forms, loose, buttons, links, unlabelled, noAlt,
    shape: document.body ? [...new Set([...document.body.querySelectorAll('*')].slice(0, 4000)
      .map(e => e.tagName.toLowerCase() + (e.classList.length ? '.' + e.classList[0] : '')))].sort().slice(0, 200) : [],
    text: document.body ? words(document.body.innerText).slice(0, 80) : '',
    summary: document.body ? document.body.innerText.replace(/\s+/g, ' ').trim().slice(0, 1200) : '' });
})()
"""

# Where a text that was just saved is on the page: "shown" anywhere, "item" in a list, a table or a heading (not in a message that goes away).
# "paged": the list has more pages, so a text that is missing here can be on another one.
FIND_JS = r"""
((wanted) => {
  const vis = (e) => e.offsetParent !== null || getComputedStyle(e).position === 'fixed';
  const passing = '[role=alert], [role=status], [role=log], [aria-live=polite], [aria-live=assertive], [role=dialog], dialog, output, '
    + ['toast', 'snack', 'notif', 'flash', 'alert', 'message', 'notice', 'success', 'banner'].map(w => '[class*="' + w + '" i]').join(', ');
  const found = {shown: false, item: false, paged: false};
  if (!document.body) return JSON.stringify(found);
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let node = walk.nextNode(); node; node = walk.nextNode()) {
    const el = node.parentElement;
    if (!el || !wanted.test(node.data) || !vis(el) || el.closest('script, style')) continue;
    found.shown = true;
    if (!el.closest(passing) && el.closest('li, tr, a, article, h1, h2, h3, [role=row], [role=listitem], [role=treeitem]')) found.item = true;
  }
  for (const f of document.querySelectorAll('input, textarea, select')) {
    if (wanted.test(f.value || '') || (f.tagName === 'SELECT' && [...f.options].some(o => wanted.test(o.text)))) found.shown = true; }
  found.paged = !!document.querySelector('[rel=next], .pagination, [class*=paginat i], [aria-label*="next page" i]')
    || [...document.querySelectorAll('button, a')].some(b => vis(b) && /^(load|show|see|view) (more|all)|^(next|older)\b/i.test(b.innerText.trim()));
  return JSON.stringify(found);
})
"""

# What the page shows now: for the checks after a step.
STATE_JS = r"""
(() => {
  const vis = (e) => e.offsetParent !== null || getComputedStyle(e).position === 'fixed';
  const wrong = [...document.querySelectorAll('input, select, textarea')].filter(f => {
    try { return !f.checkValidity(); } catch (e) { return false; } });
  const said = (all) => all.map(f => ((f.labels && f.labels[0] && f.labels[0].innerText.trim()) || f.name || f.id || f.type) + ': ' + f.validationMessage);
  const invalid = said(wrong).slice(0, 10);
  const filled = said(wrong.filter(f => !f.validity.valueMissing));  // what was typed is still there, and it is wrong
  const alerts = [...document.querySelectorAll('[role=alert], [aria-live=assertive], .error, .errors, .alert-danger, .invalid-feedback, .field-error, .error-message, .form-error')]
    .filter(e => vis(e) && e.innerText.trim()).map(e => e.innerText.trim().replace(/\s+/g, ' ').slice(0, 160)).slice(0, 6);
  return JSON.stringify({ url: location.href, title: document.title, text: document.body ? document.body.innerText.slice(0, 30000) : '',
    invalid, filled, alerts, ariaInvalid: document.querySelectorAll('[aria-invalid=true]').length,
    width: Math.max(document.documentElement.scrollWidth, document.body ? document.body.scrollWidth : 0),
    screen: document.documentElement.clientWidth,
    loadMs: (() => { const n = performance.getEntriesByType('navigation')[0]; return n ? Math.round(n.loadEventEnd || n.domContentLoadedEventEnd || 0) : 0; })() });
})()
"""


@dataclass
class Traffic:
    """What happened in the browser since the last mark."""

    script_errors: list[str] = field(default_factory=list)
    sent: list[str] = field(default_factory=list)  # requests that send data: "POST /path"
    answers: list[tuple[str, int]] = field(default_factory=list)  # (url, status) of documents and data requests
    failed: list[str] = field(default_factory=list)  # files of the app that could not be loaded
    documents: list[tuple[str, int]] = field(default_factory=list)  # (url, status) of the pages of the main frame
    navigated: bool = False
    posted: bool = False  # the newest page of the main frame is the answer to a sent form, so it cannot be opened again
    windows: int = 0  # new windows and tabs that were asked for


class Browse:
    """One headless browser for one run. Use it with ``with``."""

    def __init__(self, target_url: str, *, executable: str | None = None, resolve: Resolver = socket.getaddrinfo) -> None:
        found = executable or find_browser()
        if not found:
            raise devtools.BrowserError("No browser was found. Install Edge, Chrome or Chromium.")
        self.target_url = target_url
        self.guard = Guard(target_url, resolve)
        self._browser = devtools.Browser(browser_args(found), self.guard.host, self.guard.port)
        self._cdp: devtools.Protocol | None = None
        self._frame = ""
        self._requests: dict[str, tuple[str, str, str]] = {}  # id -> (method, url, type)
        self._main: set[str] = set()  # ids of the requests for pages of the main frame
        self.traffic = Traffic()
        self.device = "desktop"
        self.url = ""
        self._seed = ""  # the script that puts the stored data of a session back, until the next page is open
        # For the live view of a run: the pictures of the screencast, where a click lands, the address.
        self.on_frame: Callable[[bytes], None] | None = None
        self.on_point: Callable[[float, float, float, float], None] | None = None
        self.on_url: Callable[[str], None] | None = None

    def __enter__(self) -> Browse:
        self._browser.__enter__()
        cdp = self._browser.protocol
        assert cdp is not None
        self._cdp = cdp
        cdp.on_event = self._event
        cdp.call("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})
        tree = cdp.call("Page.getFrameTree")
        self._frame = str(((tree.get("frameTree") or {}).get("frame") or {}).get("id", ""))
        return self

    def __exit__(self, *exc: object) -> None:
        self._browser.close()

    @property
    def cdp(self) -> devtools.Protocol:
        if self._cdp is None:
            raise devtools.BrowserError("The browser is not running.")
        return self._cdp

    # ---------------------------------------------------------------- events

    def watch(self, on_frame: Callable[[bytes], None], on_point: Callable[[float, float, float, float], None] | None = None,
              on_url: Callable[[str], None] | None = None) -> None:
        """Send the screen of the browser while it changes (a screencast), for the live view of a run."""
        self.on_frame, self.on_point, self.on_url = on_frame, on_point, on_url
        self.cdp.call("Page.startScreencast", {"format": "jpeg", "quality": 60, "maxWidth": 1366, "maxHeight": 1200, "everyNthFrame": 1})

    def _point(self, x: float, y: float) -> None:
        if self.on_point is not None:
            width, height = SIZES.get(self.device, SIZES["desktop"])
            self.on_point(x, y, width, height)

    def _event(self, event: dict[str, Any]) -> bool:
        method, params = event.get("method"), event.get("params") or {}
        if method == "Page.screencastFrame":
            self.cdp.send("Page.screencastFrameAck", {"sessionId": params.get("sessionId")})
            if self.on_frame is not None:
                try:
                    self.on_frame(base64.b64decode(str(params.get("data", ""))))
                except ValueError:
                    pass
            return True
        if method == "Page.javascriptDialogOpening":
            # A question nobody answers would stop the page for good. "Are you sure?" is answered with no.
            self.cdp.send("Page.handleJavaScriptDialog", {"accept": params.get("type") in ("alert", "beforeunload")})
            return True
        if method == "Fetch.requestPaused":
            url = str((params.get("request") or {}).get("url", ""))
            if self.guard.allows(url):
                self.cdp.send("Fetch.continueRequest", {"requestId": params.get("requestId")})
            else:
                self.cdp.send("Fetch.failRequest", {"requestId": params.get("requestId"), "errorReason": "AccessDenied"})
            return True
        if method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            text = str((details.get("exception") or {}).get("description") or details.get("text") or "a script error")
            self.traffic.script_errors.append(text.splitlines()[0][:200])
        elif method == "Runtime.consoleAPICalled" and params.get("type") == "error":
            args = params.get("args") or [{}]
            first = args[0] if isinstance(args[0], dict) else {}
            self.traffic.script_errors.append(str(first.get("value") or first.get("description") or "an error message")[:200])
        elif method == "Network.requestWillBeSent":
            request = params.get("request") or {}
            kind = str(params.get("type", ""))
            verb = str(request.get("method", "GET")).upper()
            url = str(request.get("url", ""))
            self._requests[str(params.get("requestId"))] = (verb, url, kind)
            if kind == "Document" and params.get("frameId") == self._frame:
                self._main.add(str(params.get("requestId")))
                self.traffic.posted = verb != "GET"
            if verb in ("POST", "PUT", "PATCH", "DELETE"):
                self.traffic.sent.append(f"{verb} {urllib.parse.urlsplit(url).path or '/'}")
        elif method == "Network.responseReceived":
            verb, url, kind = self._requests.get(str(params.get("requestId")), ("GET", "", ""))
            status = int((params.get("response") or {}).get("status", 0))
            if str(params.get("requestId")) in self._main:
                self.traffic.documents.append((url[:200], status))
            if kind == "Document" or verb != "GET" or kind in ("XHR", "Fetch"):
                self.traffic.answers.append((f"{verb} {url}"[:200], status))
            if status >= 400 and self._same_app(url) and kind not in ("Document",) and not url.endswith("/favicon.ico"):
                self.traffic.failed.append(f"{url[:160]} (status {status})")
        elif method == "Network.loadingFailed":
            verb, url, kind = self._requests.get(str(params.get("requestId")), ("GET", "", ""))
            if self._same_app(url) and not params.get("canceled") and not url.endswith("/favicon.ico"):
                self.traffic.failed.append(f"{url[:160]} ({params.get('errorText', 'failed')})")
        elif method == "Page.windowOpen":
            self.traffic.windows += 1
        elif method == "Page.frameNavigated":
            frame = params.get("frame") or {}
            if not frame.get("parentId"):
                self.traffic.navigated = True
                self.url = str(frame.get("url", ""))[:500]
                if self.on_url is not None:
                    self.on_url(self.url)
        return False

    def _same_app(self, url: str) -> bool:
        parts = urllib.parse.urlsplit(url)
        return (parts.hostname or "").lower() == self.guard.host

    def mark(self) -> Traffic:
        """Start a new record of the traffic and return the old one."""
        self._pump()
        old, self.traffic = self.traffic, Traffic()
        return old

    def _pump(self, seconds: float = 0.0) -> None:
        self.cdp.collect(seconds)
        self.cdp.events.clear()

    # ----------------------------------------------------------------- pages

    def use_device(self, device: str) -> None:
        width, height = SIZES.get(device, SIZES["desktop"])
        mobile = device != "desktop"
        self.cdp.call("Emulation.setDeviceMetricsOverride", {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": mobile})
        self.cdp.call("Emulation.setTouchEmulationEnabled", {"enabled": mobile})
        self.device = device

    def fresh(self) -> None:
        """Forget cookies and stored data, so one case cannot change the next."""
        self._drop_seed()
        origin = self._origin()
        try:
            self.evaluate("(() => { try { sessionStorage.clear(); } catch (e) {} return true; })()")  # the browser call below leaves it
        except (StepProblem, devtools.BrowserError):
            pass
        self.cdp.call("Network.clearBrowserCookies")
        try:
            self.cdp.call("Storage.clearDataForOrigin", {"origin": origin, "storageTypes": "all"})
        except devtools.BrowserError:
            pass

    def clear_cache(self) -> None:
        self.cdp.call("Network.clearBrowserCache")

    def _origin(self) -> str:
        host = f"[{self.guard.host}]" if ":" in self.guard.host else self.guard.host
        return f"{self.guard.scheme}://{host}" + ("" if self.guard.port == (443 if self.guard.scheme == "https" else 80) else f":{self.guard.port}")

    def session(self) -> dict[str, Any]:
        """What makes this browser logged in: cookies and stored data. It is kept in memory only, never saved."""
        cookies = self.cdp.call("Network.getAllCookies").get("cookies") or []
        stored = self.evaluate("(() => { try { return location.origin === " + json.dumps(self._origin()) + " ?"
                               " JSON.stringify({local: {...localStorage}, session: {...sessionStorage}}) : ''; } catch (e) { return ''; } })()")
        return {"cookies": cookies, "stored": json.loads(stored) if stored else {}}

    def restore(self, session: dict[str, Any]) -> None:
        """Be logged in again with a kept session. The stored data is back when the next page opens."""
        keys = ("name", "value", "domain", "path", "secure", "httpOnly", "sameSite", "priority", "sourceScheme", "sourcePort", "partitionKey")
        cookies = [{**{k: c[k] for k in keys if k in c}, **({"expires": c["expires"]} if c.get("expires", -1) > 0 else {})}
                   for c in session["cookies"]]
        if cookies:
            self.cdp.call("Network.setCookies", {"cookies": cookies})
        if any(session["stored"].values()):
            source = ("(() => { if (location.origin !== " + json.dumps(self._origin()) + " || window !== window.top) return;"
                      " const kept = " + json.dumps(session["stored"]) + "; try {"
                      " for (const [k, v] of Object.entries(kept.local || {})) localStorage.setItem(k, v);"
                      " for (const [k, v] of Object.entries(kept.session || {})) sessionStorage.setItem(k, v); } catch (e) {} })()")
            self._seed = str(self.cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": source}).get("identifier", ""))

    def _drop_seed(self) -> None:
        if self._seed:
            self.cdp.call("Page.removeScriptToEvaluateOnNewDocument", {"identifier": self._seed})
            self._seed = ""

    def goto(self, url: str) -> None:
        try:
            self._goto(url)
        finally:
            self._drop_seed()

    def _goto(self, url: str) -> None:
        self.cdp.events.clear()
        answer = self.cdp.call("Page.navigate", {"url": url})
        if answer.get("errorText"):
            raise StepProblem(f"The page {url} could not be opened ({answer['errorText']}).")
        if not answer.get("loaderId"):
            # Only the part after "#" is new (or nothing): the browser stays in the same document and never says
            # "loaded". By way of an empty page it is a new visit, without what the last case left in it.
            # (A reload is no way out: it can bring back the address from before.)
            self.cdp.call("Page.navigate", {"url": "about:blank"})
            self.cdp.wait_for("Page.loadEventFired", LOAD_TIMEOUT_S)
            self.cdp.events.clear()
            self.cdp.call("Page.navigate", {"url": url})
        if not self.cdp.wait_for("Page.loadEventFired", LOAD_TIMEOUT_S):
            raise StepProblem(f"The page {url} did not finish loading in {int(LOAD_TIMEOUT_S)} seconds.")
        self._pump(SETTLE_S)

    def settle(self) -> None:
        """After a click: wait for a page that is loading because of it."""
        self.cdp.collect(AFTER_ACTION_S)
        loading = any(e.get("method") in ("Page.frameStartedLoading", "Page.frameRequestedNavigation")
                      and (e.get("params") or {}).get("frameId") == self._frame for e in self.cdp.events)
        if loading and not any(e.get("method") == "Page.loadEventFired" for e in self.cdp.events):
            self.cdp.wait_for("Page.loadEventFired", LOAD_TIMEOUT_S)
            self.cdp.collect(SETTLE_S)
        elif not loading:
            self.wait_until_quiet()
        self.cdp.events.clear()

    def wait_until_quiet(self) -> None:
        """A script app answers on the same page, often after a second ("Checking…", then the message)."""
        end = time.monotonic() + QUIET_LIMIT_S
        shown, since = None, time.monotonic()
        while time.monotonic() < end and time.monotonic() - since < QUIET_S:
            try:
                now = self.evaluate("location.href + ' ' + (document.body ? document.body.innerText : '')")
            except (StepProblem, devtools.BrowserError):
                now = None  # the page is changing at this moment
            if now is None or now != shown:
                shown, since = now, time.monotonic()
            self.cdp.collect(0.2)

    def evaluate(self, expression: str) -> Any:
        try:
            result = self.cdp.call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True})
        except devtools.PageMoved as moved:
            raise StepProblem(str(moved)) from None
        if result.get("exceptionDetails"):
            raise StepProblem("The page refused a script of the test.")
        return (result.get("result") or {}).get("value")

    def snapshot(self) -> dict[str, Any]:
        found = self.evaluate(SNAPSHOT_JS)
        return json.loads(found) if isinstance(found, str) else {}

    def state(self) -> dict[str, Any]:
        found = self.evaluate(STATE_JS)
        return json.loads(found) if isinstance(found, str) else {}

    def picture(self) -> bytes:
        shot = self.cdp.call("Page.captureScreenshot", {"format": "jpeg", "quality": PICTURE_QUALITY})
        try:
            return base64.b64decode(str(shot.get("data", "")))
        except ValueError:
            return b""

    # --------------------------------------------------------------- actions

    def _find(self, selector: str) -> dict[str, Any]:
        """Where the element is, once it stands still: a page that scrolls or moves softly would make a click miss."""
        box = self._measure(selector)
        for _ in range(15):
            self.cdp.collect(0.05)
            again = self._measure(selector)
            if abs(again["x"] - box["x"]) < 1 and abs(again["y"] - box["y"]) < 1:
                return again
            box = again
        return box

    def _measure(self, selector: str) -> dict[str, Any]:
        found = self.evaluate(
            "(() => { const el = document.querySelector(" + json.dumps(selector) + ");"
            " if (!el) return JSON.stringify({missing: true});"
            " el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});"
            " const r = el.getBoundingClientRect(); const x = r.left + r.width / 2, y = r.top + r.height / 2;"
            " const top = document.elementFromPoint(x, y);"
            " const free = !top || top === el || el.contains(top) || top.contains(el) || (el.labels && [...el.labels].some(l => l.contains(top)));"
            " const name = (t) => t.tagName.toLowerCase() + (t.id ? '#' + t.id : '') + (t.className && typeof t.className === 'string' ? '.' + t.className.trim().split(/\\s+/).slice(0, 2).join('.') : '');"
            " const css = getComputedStyle(el); const sends = el.form && (el.type === 'submit' || el.type === 'image');"
            " const hidden = !!sends && (css.opacity === '0' || css.pointerEvents === 'none') && el.getAttribute('aria-hidden') === 'true';"
            " return JSON.stringify({x, y, w: r.width, h: r.height, covered: free ? '' : name(top), disabled: !!el.disabled, hidden}); })()"
        )
        box = json.loads(found) if isinstance(found, str) else {"missing": True}
        if box.get("missing"):
            raise StepProblem("The element is not on the page.")
        if not box.get("w") or not box.get("h"):
            raise NotShown("The element is on the page, but it cannot be seen.")
        return box

    def click(self, selector: str) -> str:
        """Click like a mouse. Returns a note when a user cannot do it that way."""
        box = self._find(selector)
        if box.get("hidden"):
            return self._press_enter(selector)
        for _ in range(3):  # the page may move when the mouse does (a menu that hides): a user looks again before pressing
            self.cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": float(box["x"]), "y": float(box["y"])})
            aimed, box = box, self._find(selector)
            if abs(aimed["x"] - box["x"]) < 1 and abs(aimed["y"] - box["y"]) < 1:
                break
        if box.get("covered"):
            raise StepProblem(f"Something covers it, so it cannot be clicked ({box['covered']}).")
        x, y = float(box["x"]), float(box["y"])
        self._point(x, y)
        self.cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1})
        self.cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})
        self.settle()
        return ""

    def _press_enter(self, selector: str) -> str:
        """The app hides the send button on purpose (from the eye and from screen readers): its users press Enter."""
        ready = self.evaluate(
            "(() => { const el = document.querySelector(" + json.dumps(selector) + ");"
            " const f = [...el.form.elements].filter(e => e.tagName === 'INPUT' && e.offsetParent !== null"
            " && !['hidden', 'submit', 'button', 'checkbox', 'radio', 'file', 'image', 'reset'].includes(e.type)).pop();"
            " if (!f) return false; f.focus(); return true; })()"
        )
        if not ready:
            raise StepProblem("The send button is hidden, and the form has no field to press Enter in.")
        key = {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13}
        self.cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "text": "\r", **key})
        self.cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", **key})
        self.settle()
        return "with the Enter key: the button is hidden"

    def _mark_and_click(self, script: str, tries: int = 10) -> str:
        """Click the element that a script chooses (a function that returns it, or nothing). Returns its text, or "" when there is none."""
        for _ in range(tries):
            text = self.evaluate("(() => { for (const e of document.querySelectorAll('[data-qa-bot]')) e.removeAttribute('data-qa-bot');"
                                 " const vis = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== 'hidden'; };"
                                 f" const el = ({script})(vis); if (!el) return ''; el.setAttribute('data-qa-bot', '1');"
                                 " return (el.innerText || el.value || el.getAttribute('aria-label') || 'it').trim().replace(/\\s+/g, ' ').slice(0, 80) || 'it'; })()")
            if text:
                self.click("[data-qa-bot]")
                return str(text)
            self.cdp.collect(0.2)
        return ""

    def press(self, selector: str, text: str) -> None:
        """Click a button only when it is the one that was read: on a page that changed, the same place can hold "Delete"."""
        wanted = json.dumps(text)
        words = "(e) => (e.innerText || e.value || e.getAttribute('aria-label') || e.title || '').trim().replace(/\\s+/g, ' ').slice(0, 80)"
        found = self._mark_and_click(
            f"(vis) => {{ const words = {words}; let el = null; try {{ el = document.querySelector({json.dumps(selector)}); }} catch (e) {{}}"
            f" return el && vis(el) && words(el) === {wanted} ? el : [...document.querySelectorAll('button, [role=button], input[type=button], [role=tab], summary')]"
            f".find(e => vis(e) && !e.form && words(e) === {wanted}); }}")
        if not found:
            raise CannotUse("The button is not on the page now. If it is gone for good, read the app again.")

    def pick(self, selector: str) -> str:
        """Open a list that a script draws, and take its first real choice. Returns the choice."""
        self.click(selector)
        choice = ("(vis) => { const all = [...document.querySelectorAll('[role=option], [role=listbox] li')].filter(e => vis(e) && e.getAttribute('aria-disabled') !== 'true'"
                  " && (e.innerText || '').trim() && !/^(select|choose|please|none|no |-)/i.test(e.innerText.trim()));"
                  " return all.find(e => e.getAttribute('aria-selected') !== 'true') || all[0]; }")
        found = self._mark_and_click(choice, 5)
        if not found:
            self.key("ArrowDown")
            found = self._mark_and_click(choice, 5)
        if not found:
            self.key("Escape")
            raise CannotUse("QA Bot found no choices after opening this list.")
        return found

    def pick_date(self, selector: str) -> str:
        """Open a calendar that a script draws, and take a day in the middle of the month."""
        before = self.value_of(selector)
        self.click(selector)
        day = self._mark_and_click(
            "(vis) => { const days = [...document.querySelectorAll('[role=gridcell], [role=gridcell] button, td, td button, [class*=day i]')].filter(e => vis(e)"
            " && /^\\d{1,2}$/.test((e.innerText || '').trim()) && !e.disabled && e.getAttribute('aria-disabled') !== 'true' && !e.querySelector('button')"
            " && !/disabled|outside|other/i.test(e.className)); return days.find(e => e.innerText.trim() === '15') || days[days.length - 1]; }")
        after = self.value_of(selector) if day else before
        if not after or after == before:
            raise CannotUse("QA Bot could not choose a day in this calendar.")
        return after

    def slide(self, selector: str) -> str:
        """Move a slider with the arrow keys, as its users without a mouse do. Returns the new value."""
        self._find(selector)
        read = f"(() => {{ const e = document.querySelector({json.dumps(selector)}); return e ? (e.getAttribute('aria-valuenow') || e.value || '') : ''; }})()"
        self.evaluate(f"(() => {{ document.querySelector({json.dumps(selector)}).focus(); return true; }})()")
        before = self.evaluate(read)
        for name in ("ArrowRight", "ArrowLeft"):  # at its end it moves only the other way
            for _ in range(3):
                self.key(name)
            now = self.evaluate(read)
            if now != before:
                return str(now)
        raise StepProblem("The slider does not move with the arrow keys, so people without a mouse cannot use it.")

    def key(self, name: str) -> None:
        code = {"ArrowLeft": 37, "ArrowUp": 38, "ArrowRight": 39, "ArrowDown": 40, "Escape": 27}[name]
        key = {"key": name, "code": name, "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code}
        self.cdp.call("Input.dispatchKeyEvent", {"type": "rawKeyDown", **key})
        self.cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", **key})
        self.cdp.collect(0.1)

    def find_text(self, value: str) -> dict[str, bool]:
        """Where a text is on the page (see FIND_JS). An app may write "QA test 12" as "qa-test-12"."""
        pattern = "[^a-z0-9]*".join(re.escape(part) for part in re.findall(r"[a-z0-9]+", value.lower()))
        return json.loads(self.evaluate(f"{FIND_JS.strip()}(new RegExp({json.dumps(pattern)}, 'i'))"))

    def looks(self) -> str:
        """Changes when anything in the page changes."""
        return str(self.evaluate("(() => { let h = 0; const t = location.href + document.documentElement.outerHTML.replaceAll(' data-qa-bot=\"1\"', ''); for (let i = 0; i < t.length; i++)"
                                 " h = (h * 31 + t.charCodeAt(i)) | 0; return h + ' ' + t.length + ' ' + scrollY; })()"))

    def fill(self, selector: str, value: str) -> None:
        box = self._find(selector)
        if box.get("x") is not None:
            self._point(float(box["x"]), float(box["y"]))
        ok = self.evaluate(
            "(() => { const el = document.querySelector(" + json.dumps(selector) + "); if (!el) return false; el.focus();"
            " if (el.isContentEditable) { getSelection().selectAllChildren(el); document.execCommand('delete'); return true; }"
            " const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
            " const set = Object.getOwnPropertyDescriptor(proto, 'value').set;"
            " if (['range', 'date', 'time', 'month', 'week', 'datetime-local', 'color'].includes(el.type)) {"  # typing does not reach these
            " set.call(el, " + json.dumps(value) + "); for (const n of ['input', 'change']) el.dispatchEvent(new Event(n, {bubbles: true})); return 'set'; }"
            " set.call(el, '');"
            " el.dispatchEvent(new Event('input', {bubbles: true})); return true; })()"
        )
        if not ok:
            raise StepProblem("The field is not on the page.")
        if ok == "set":
            return
        if value:
            self.cdp.call("Input.insertText", {"text": value})
        self.evaluate("(() => { const el = document.querySelector(" + json.dumps(selector) + ");"
                      " if (el) el.dispatchEvent(new Event('change', {bubbles: true})); return true; })()")

    def choose(self, selector: str, value: str) -> None:
        self._find(selector)
        ok = self.evaluate(
            "(() => { const el = document.querySelector(" + json.dumps(selector) + "); if (!el) return false;"
            " el.value = " + json.dumps(value) + "; el.dispatchEvent(new Event('input', {bubbles: true}));"
            " el.dispatchEvent(new Event('change', {bubbles: true})); return el.value === " + json.dumps(value) + "; })()"
        )
        if not ok:
            raise StepProblem(f"The choice {value!r} is not in the list.")

    def value_of(self, selector: str) -> str:
        found = self.evaluate("(() => { const el = document.querySelector(" + json.dumps(selector) + "); return el ? String(el.value) : null; })()")
        if found is None:
            raise StepProblem("The field is not on the page.")
        return str(found)

    def same_site_links(self, limit: int = 30, *, inside: bool = False) -> list[tuple[str, int]]:
        """The status of the links of this page to the app itself (read with GET, like a visitor).

        ``inside``: somebody is logged in, so also links such as "Approve" are left alone."""
        links = json.loads(self.evaluate(
            "JSON.stringify([...document.querySelectorAll('a[href]')].filter(a => { try { const u = new URL(a.href, location.href);"
            " return u.origin === location.origin && !(u.hash && u.pathname === location.pathname); } catch (e) { return false; } })"
            ".map(a => [new URL(a.href, location.href).href, [a.innerText, a.title, a.getAttribute('aria-label')].filter(Boolean).join(' ')]))") or "[]")
        # An address that one link calls "Approve" is left alone, also when another link to it says something else.
        acts = {url.split("#")[0] for url, text in links if does_something(url, text, inside=inside)}
        wanted = [url for url in dict.fromkeys(url.split("#")[0] for url, _text in links) if url not in acts][:limit]
        found = self.evaluate(
            "(async () => { const out = []; for (const href of " + json.dumps(wanted) + ") { const u = new URL(href);"
            " try { const r = await fetch(u.href, {method: 'GET', redirect: 'follow', credentials: 'same-origin'}); out.push([u.href, r.status]); }"
            " catch (e) { out.push([u.href, 0]); } } return JSON.stringify(out); })()"
        )
        return [(str(u), int(s)) for u, s in json.loads(found)] if isinstance(found, str) else []


def wait(seconds: float) -> None:
    time.sleep(seconds)
