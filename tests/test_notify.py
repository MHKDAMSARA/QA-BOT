"""Tests for the push message. A small server on 127.0.0.1 stands in for ntfy."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from qa import notify
from qa.notify import NotifyError, check_url, message_for, send


class FakeNtfy:
    def __init__(self) -> None:
        self.posts: list[tuple[str, str, dict[str, str]]] = []  # path, body, headers
        self.status = 200
        self.redirect_to: str | None = None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8")
                fake.posts.append((self.path, body, dict(self.headers)))
                self.send_response(302 if fake.redirect_to else fake.status)
                if fake.redirect_to:
                    self.send_header("Location", fake.redirect_to)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/my-topic"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def ntfy(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeNtfy]:
    monkeypatch.delenv(notify.TOKEN_ENV, raising=False)
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    server = FakeNtfy()
    yield server
    server.stop()


def test_the_message_is_a_fixed_sentence_with_one_number() -> None:
    assert message_for(False, 3) == "QA run finished: 3 new item(s)."
    assert message_for(False, None) == "QA run finished: 0 new item(s)."
    assert message_for(True, 3) == "QA run failed. Look at the report on the machine."


def test_the_address_must_be_https_or_this_machine() -> None:
    assert check_url(" https://ntfy.sh/a-long-secret-name ") == "https://ntfy.sh/a-long-secret-name"
    assert check_url("https://push.example.org:8443/qa") == "https://push.example.org:8443/qa"
    assert check_url("http://127.0.0.1:8080/qa") == "http://127.0.0.1:8080/qa"
    assert check_url("http://localhost/qa") == "http://localhost/qa"
    bad = [
        "http://ntfy.sh/topic",  # plain http to another machine
        "http://192.168.1.5/topic",
        "https://ntfy.sh",  # no topic
        "https://ntfy.sh/",
        "ftp://ntfy.sh/topic",
        "ntfy.sh/topic",
        "https://user:secret@ntfy.sh/topic",
        "https://ntfy.sh/topic?auth=secret",
        "https://ntfy.sh:port/topic",
        "",
    ]
    for address in bad:
        with pytest.raises(NotifyError) as info:
            check_url(address)
        assert "secret" not in str(info.value), address


def test_send_posts_only_the_text(ntfy: FakeNtfy) -> None:
    send(ntfy.url, message_for(False, 2))
    ((path, body, headers),) = ntfy.posts
    assert path == "/my-topic" and body == "QA run finished: 2 new item(s)."
    assert "Authorization" not in headers
    # Nothing of the machine or the project is in the request: only the plain headers of HTTP.
    assert set(headers) <= {"Accept-Encoding", "Connection", "Content-Length", "Content-Type", "Host", "User-Agent"}
    assert headers["User-Agent"].startswith("Python-urllib/") and headers["Content-Type"].startswith("text/plain")


def test_the_token_comes_from_the_environment(ntfy: FakeNtfy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(notify.TOKEN_ENV, "tk_4f9a1c77e2b0")
    send(ntfy.url, "text")
    assert ntfy.posts[0][2]["Authorization"] == "Bearer tk_4f9a1c77e2b0"


def test_problems_are_one_sentence_without_the_token(ntfy: FakeNtfy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(notify.TOKEN_ENV, "tk_4f9a1c77e2b0")
    ntfy.status = 403
    with pytest.raises(NotifyError) as info:
        send(ntfy.url, "text")
    assert str(info.value) == "The ntfy server refused the message (status 403)."

    other = FakeNtfy()
    try:
        ntfy.redirect_to = other.url
        with pytest.raises(NotifyError, match="status 302"):
            send(ntfy.url, "text")
        assert other.posts == []  # the token was not carried to another server
    finally:
        other.stop()

    url = ntfy.url
    ntfy.stop()
    with pytest.raises(NotifyError) as info:
        send(url, "text", timeout=5)
    assert str(info.value) == "The ntfy server did not answer." and "tk_" not in str(info.value)
