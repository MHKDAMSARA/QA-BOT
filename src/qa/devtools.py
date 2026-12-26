"""Drive a headless browser with the DevTools protocol, with plain Python.

The browser (Edge, Chrome or Chromium) is started with a debugging port on
this machine only (127.0.0.1, a random port). This module talks to it over
a WebSocket and asks for a few things:

* open a page at a screen size (desktop, tablet, phone),
* the script errors, and the files of the page that could not be loaded,
* how wide the page is, compared with the screen,
* how long the page needed to load,
* the page as its scripts built it, and a picture of it.

The website check asks nothing else: no click, no typing, no form. The AI QA
engineer (qa.studio.browse) uses the same client to click and type, in an app
that the owner allowed, with its own network guard.

The WebSocket client and the protocol client are small and written here,
so nothing has to be installed. Only one page is driven at a time.

While a check runs, the debugging port is open on 127.0.0.1. Programs on
the same machine could connect to it. The pages that the browser opens
cannot: every address except the checked site goes to a proxy that does
not exist (see qa.browsercheck.browser_args).
"""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import subprocess
import tempfile
import time
import urllib.parse
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from qa import winjob
from qa.sandbox import IS_WINDOWS, _kill_group

MAX_MESSAGE_BYTES = 40 * 1024 * 1024
MAX_HTML_CHARS = 2_000_000
START_TIMEOUT_S = 20.0
PAGE_TIMEOUT_S = 25.0
SETTLE_S = 1.2  # after the load event: time for late scripts and their errors
_PORT_FILE = "DevToolsActivePort"


class BrowserError(Exception):
    """The browser could not be used. The text is one simple sentence."""


class PageMoved(BrowserError):
    """The page went to another one while it was asked. The browser itself works."""


_MOVED = re.compile(r"context was destroyed|cannot find (?:default execution )?context|target navigated|promise was collected", re.I)


def _mask(data: bytes, key: bytes) -> bytes:
    if not data:
        return b""
    repeated = (key * (len(data) // 4 + 1))[: len(data)]
    return (int.from_bytes(data, "big") ^ int.from_bytes(repeated, "big")).to_bytes(len(data), "big")


class WebSocket:
    """A small WebSocket client (RFC 6455): text messages, ping and close. For 127.0.0.1 only."""

    def __init__(self, sock: socket.socket, buffered: bytes = b"") -> None:
        self.sock = sock
        self._buffer = bytearray(buffered)
        self._parts: list[bytes] = []  # pieces of a message that came in several frames

    @classmethod
    def connect(cls, port: int, path: str, timeout: float) -> WebSocket:
        sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(request.encode("ascii"))
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk or len(head) > 65536:
                sock.close()
                raise BrowserError("The browser did not open its debugging connection.")
            head += chunk
        status_line, _, rest = head.partition(b"\r\n")
        if b" 101 " not in status_line + b" ":
            sock.close()
            raise BrowserError("The browser refused its debugging connection.")
        return cls(sock, rest.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in rest else b"")

    def _fill(self, size: int) -> None:
        """Make sure the buffer holds ``size`` bytes. A timeout leaves the buffer as it was."""
        while len(self._buffer) < size:
            chunk = self.sock.recv(max(65536, size - len(self._buffer)))
            if not chunk:
                raise BrowserError("The browser closed its debugging connection.")
            self._buffer += chunk

    def _frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])
        size = len(payload)
        if size < 126:
            header.append(0x80 | size)
        elif size < 65536:
            header += bytes([0x80 | 126]) + size.to_bytes(2, "big")
        else:
            header += bytes([0x80 | 127]) + size.to_bytes(8, "big")
        key = os.urandom(4)  # a client always masks what it sends
        self.sock.sendall(bytes(header) + key + _mask(payload, key))

    def send(self, text: str) -> None:
        self._frame(0x1, text.encode("utf-8"))

    def recv(self) -> str:
        """The next text message. Raises socket.timeout (TimeoutError) when none comes in time."""
        while True:
            self._fill(2)
            first, second = self._buffer[0], self._buffer[1]
            size, offset = second & 0x7F, 2
            if size == 126:
                self._fill(4)
                size, offset = int.from_bytes(self._buffer[2:4], "big"), 4
            elif size == 127:
                self._fill(10)
                size, offset = int.from_bytes(self._buffer[2:10], "big"), 10
            if size > MAX_MESSAGE_BYTES:
                raise BrowserError("The browser sent a message that is too big.")
            key = b""
            if second & 0x80:
                self._fill(offset + 4)
                key, offset = bytes(self._buffer[offset : offset + 4]), offset + 4
            self._fill(offset + size)
            payload = bytes(self._buffer[offset : offset + size])
            del self._buffer[: offset + size]  # only now: a timeout before this point loses nothing
            if key:
                payload = _mask(payload, key)
            opcode = first & 0x0F
            if opcode == 0x8:
                raise BrowserError("The browser closed its debugging connection.")
            if opcode == 0x9:
                self._frame(0xA, payload)  # an answer to a ping
                continue
            if opcode == 0xA:
                continue
            self._parts.append(payload)
            if first & 0x80:
                message, self._parts = b"".join(self._parts), []
                return message.decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self._frame(0x8, b"")
        except OSError:
            pass
        self.sock.close()


class Protocol:
    """Calls and events of the DevTools protocol, over one WebSocket, for one page."""

    def __init__(self, socket_: WebSocket) -> None:
        self._ws = socket_
        self._next = 0
        self.session = ""
        self.events: list[dict[str, Any]] = []
        # Sees every event first. When it gives True, the event is handled and not kept.
        # It may use send(), never call() (that would wait inside a wait).
        self.on_event: Callable[[dict[str, Any]], bool] | None = None

    def _keep(self, message: dict[str, Any]) -> None:
        if "method" not in message:
            return  # the answer to a call that nobody waits for
        if self.on_event is not None and self.on_event(message):
            return
        self.events.append(message)

    def send(self, method: str, params: dict[str, Any] | None = None, *, page: bool = True) -> None:
        """Send a call and do not wait: its answer is dropped."""
        self._next += 1
        message: dict[str, Any] = {"id": self._next, "method": method, "params": params or {}}
        if page and self.session:
            message["sessionId"] = self.session
        self._ws.send(json.dumps(message))

    def _read(self, deadline: float) -> dict[str, Any]:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        self._ws.sock.settimeout(left)
        message = json.loads(self._ws.recv())
        return message if isinstance(message, dict) else {}

    def call(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = PAGE_TIMEOUT_S, page: bool = True) -> dict[str, Any]:
        self._next += 1
        mine = self._next  # on_event may send while this call waits, and that changes _next
        message: dict[str, Any] = {"id": mine, "method": method, "params": params or {}}
        if page and self.session:
            message["sessionId"] = self.session
        self._ws.send(json.dumps(message))
        deadline = time.monotonic() + timeout
        while True:
            try:
                answer = self._read(deadline)
            except (TimeoutError, socket.timeout):
                raise BrowserError(f"The browser did not answer in time ({method}).") from None
            if answer.get("id") == mine:
                if "error" in answer:
                    if _MOVED.search(str((answer["error"] or {}).get("message", ""))):
                        raise PageMoved("The page moved to another one at this moment.")
                    raise BrowserError(f"The browser refused {method}.")
                result = answer.get("result")
                return result if isinstance(result, dict) else {}
            self._keep(answer)

    def wait_for(self, method: str, seconds: float) -> bool:
        """Wait for one event. True when it came."""
        deadline = time.monotonic() + seconds
        while True:
            if any(event.get("method") == method for event in self.events):
                return True
            try:
                self._keep(self._read(deadline))
            except (TimeoutError, socket.timeout):
                return False

    def collect(self, seconds: float) -> None:
        """Keep reading events for a while."""
        deadline = time.monotonic() + seconds
        while True:
            try:
                self._keep(self._read(deadline))
            except (TimeoutError, socket.timeout):
                return


@dataclass
class Visit:
    """What the browser saw when it opened one page at one screen size."""

    url: str
    device: str
    loaded: bool = False
    error: str = ""  # why the page could not be opened
    script_errors: list[str] = field(default_factory=list)
    failed_files: list[str] = field(default_factory=list)  # files of the same site: "url (status 404)"
    other_sites: list[str] = field(default_factory=list)  # files of other sites, not loaded by design
    page_width: int = 0
    screen_width: int = 0
    load_ms: int = 0
    html: str = ""
    picture: bytes = b""


_EVALUATE_SIZES = (
    "JSON.stringify({w: Math.max(document.documentElement.scrollWidth, document.body ? document.body.scrollWidth : 0),"
    " s: document.documentElement.clientWidth, t: (() => { const n = performance.getEntriesByType('navigation')[0];"
    " return n ? Math.round(n.loadEventEnd || n.domContentLoadedEventEnd || 0) : 0; })()})"
)


def _same_site(url: str, host: str, port: int) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
        found = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return False
    return (parts.hostname or "").lower() == host.lower() and found == port


class Browser:
    """One headless browser for one check. Use it with ``with``: it is always stopped."""

    def __init__(self, args: Sequence[str], host: str, port: int) -> None:
        self._args = list(args)
        self._host = host
        self._port = port
        self._profile = tempfile.TemporaryDirectory(prefix="qa-browser-", ignore_cleanup_errors=True)
        self._proc: subprocess.Popen[bytes] | None = None
        self._job: int | None = None
        self._ws: WebSocket | None = None
        self.protocol: Protocol | None = None

    def __enter__(self) -> Browser:
        try:
            self._start()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _start(self) -> None:
        profile = Path(self._profile.name)
        args = [*self._args, f"--user-data-dir={profile}", "--remote-debugging-port=0", "about:blank"]
        self._job = winjob.new_job() if IS_WINDOWS else None
        try:
            self._proc = subprocess.Popen(  # noqa: S603 - a fixed program and argv list, no shell
                args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
            )
        except OSError:
            raise BrowserError("The browser could not be started.") from None
        if self._job is not None:
            winjob.add_process(self._job, self._proc.pid)
        port_file = profile / _PORT_FILE
        deadline = time.monotonic() + START_TIMEOUT_S
        while True:
            try:
                port_text, path = port_file.read_text(encoding="utf-8").split("\n")[:2]
                port = int(port_text)
                break
            except (OSError, ValueError):
                # Exit code 0: the starter handed over to the browser itself (Edge does so after an
                # update), which writes the port file a moment later. Any other end is a failure.
                if time.monotonic() > deadline or self._proc.poll() not in (None, 0):
                    raise BrowserError("The browser did not start its debugging connection.") from None
                time.sleep(0.1)
        self._ws = WebSocket.connect(port, path.strip(), timeout=START_TIMEOUT_S)
        self.protocol = Protocol(self._ws)
        target = self.protocol.call("Target.createTarget", {"url": "about:blank"}, page=False)
        attached = self.protocol.call("Target.attachToTarget", {"targetId": target.get("targetId"), "flatten": True}, page=False)
        self.protocol.session = str(attached.get("sessionId", ""))
        for domain in ("Page.enable", "Runtime.enable", "Network.enable"):
            self.protocol.call(domain)

    def close(self) -> None:
        if self.protocol is not None:
            try:
                self.protocol.call("Browser.close", page=False, timeout=3)
            except (BrowserError, OSError):
                pass
            self.protocol = None
        if self._ws is not None:
            try:
                self._ws.close()
            except OSError:
                pass
            self._ws = None
        proc, self._proc = self._proc, None
        if proc is not None:
            _kill_group(proc, self._job)
        elif self._job is not None:
            winjob.end_job(self._job)
        self._job = None
        self._profile.cleanup()

    def visit(self, url: str, device: str, size: tuple[int, int], *, want_html: bool, want_picture: bool) -> Visit:
        """Open one page at one screen size and report what happened."""
        cdp = self.protocol
        if cdp is None:
            raise BrowserError("The browser is not running.")
        visit = Visit(url=url, device=device, screen_width=size[0])
        mobile = device != "desktop"
        cdp.call("Emulation.setDeviceMetricsOverride", {"width": size[0], "height": size[1], "deviceScaleFactor": 1, "mobile": mobile})
        cdp.call("Emulation.setTouchEmulationEnabled", {"enabled": mobile})
        cdp.events.clear()
        answer = cdp.call("Page.navigate", {"url": url})
        if answer.get("errorText"):
            visit.error = str(answer["errorText"])
            return visit
        visit.loaded = cdp.wait_for("Page.loadEventFired", PAGE_TIMEOUT_S)
        cdp.collect(SETTLE_S)
        self._read_events(cdp.events, visit)
        try:
            sizes = json.loads(self._evaluate(_EVALUATE_SIZES) or "{}")
            visit.page_width, visit.screen_width, visit.load_ms = int(sizes.get("w", 0)), int(sizes.get("s", size[0])), int(sizes.get("t", 0))
        except (ValueError, TypeError, AttributeError):
            pass
        if want_html:
            visit.html = (self._evaluate("document.documentElement.outerHTML") or "")[:MAX_HTML_CHARS]
        if want_picture:
            shot = cdp.call("Page.captureScreenshot", {"format": "png"})
            try:
                visit.picture = base64.b64decode(str(shot.get("data", "")))
            except ValueError:
                visit.picture = b""
        return visit

    def _evaluate(self, expression: str) -> str | None:
        assert self.protocol is not None
        result = self.protocol.call("Runtime.evaluate", {"expression": expression, "returnByValue": True})
        value = result.get("result", {}).get("value") if isinstance(result.get("result"), dict) else None
        return value if isinstance(value, str) else None

    def _read_events(self, events: list[dict[str, Any]], visit: Visit) -> None:
        urls: dict[str, str] = {}
        for event in events:
            method, params = event.get("method"), event.get("params") or {}
            if method == "Network.requestWillBeSent":
                urls[str(params.get("requestId"))] = str((params.get("request") or {}).get("url", ""))
            elif method == "Network.responseReceived":
                response = params.get("response") or {}
                url, status = str(response.get("url", "")), int(response.get("status", 0) or 0)
                if status >= 400 and params.get("type") != "Document" and _same_site(url, self._host, self._port) and not _browser_own(url):
                    visit.failed_files.append(f"{_short(url)} (status {status})")
            elif method == "Network.loadingFailed":
                url = urls.get(str(params.get("requestId")), "")
                if not url or url.startswith(("data:", "blob:")) or params.get("canceled") or _browser_own(url):
                    continue
                if _same_site(url, self._host, self._port):
                    if params.get("type") != "Document":
                        visit.failed_files.append(f"{_short(url)} ({params.get('errorText', 'failed')})")
                else:
                    visit.other_sites.append(_short(url))
            elif method == "Runtime.exceptionThrown":
                details = params.get("exceptionDetails") or {}
                exception = details.get("exception") or {}
                text = str(exception.get("description") or details.get("text") or "a script error")
                visit.script_errors.append(text.splitlines()[0][:200])
            elif method == "Runtime.consoleAPICalled" and params.get("type") == "error":
                args = params.get("args") or [{}]
                first = args[0] if isinstance(args[0], dict) else {}
                visit.script_errors.append(str(first.get("value") or first.get("description") or "an error message")[:200])
        visit.failed_files = list(dict.fromkeys(visit.failed_files))
        visit.other_sites = list(dict.fromkeys(visit.other_sites))
        visit.script_errors = list(dict.fromkeys(visit.script_errors))


def _browser_own(url: str) -> bool:
    """A request that the browser makes by itself, not the page (the icon of the tab)."""
    return urllib.parse.urlsplit(url).path == "/favicon.ico"


def _short(url: str) -> str:
    return url if len(url) <= 120 else url[:117] + "..."
