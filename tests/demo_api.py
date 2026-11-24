"""A small API server for tests. It listens on 127.0.0.1 only.

Each route is (method, path) -> an answer. Every request is kept, so a test
can see what was sent, and that another server got nothing.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit


@dataclass
class Seen:
    method: str
    path: str  # with the query
    headers: dict[str, str]
    body: bytes


@dataclass
class Route:
    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    delay_s: float = 0.0
    handler: Callable[[Seen], tuple[int, bytes]] | None = None  # for an answer that changes


class DemoApi:
    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], Route] = {}
        self.requests: list[Seen] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def route(
        self,
        method: str,
        path: str,
        status: int = 200,
        *,
        json_body: Any = None,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        delay_s: float = 0.0,
        handler: Callable[[Seen], tuple[int, bytes]] | None = None,
    ) -> None:
        all_headers = dict(headers or {})
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            all_headers.setdefault("Content-Type", "application/json")
        self.routes[(method, path)] = Route(status, body, all_headers, delay_s, handler)

    def paths(self) -> list[str]:
        """Method and path of every request, in order."""
        return [f"{seen.method} {seen.path}" for seen in self.requests]


def _handler(api: DemoApi) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def _answer(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            seen = Seen(self.command, self.path, dict(self.headers), self.rfile.read(length) if length else b"")
            api.requests.append(seen)
            route = api.routes.get((self.command, urlsplit(self.path).path))
            if route is None:
                route = Route(404, b'{"error": "not found"}', {"Content-Type": "application/json"})
            if route.delay_s:
                time.sleep(route.delay_s)
            status, body = (route.status, route.body) if route.handler is None else route.handler(seen)
            try:
                self.send_response(status)
                for name, value in route.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
            except OSError:
                pass  # the client did not wait

        do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _answer  # noqa: N815

    return Handler
