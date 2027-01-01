from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

MODEL = 'tiny-model:1b'
DIGEST = 'd' * 64
TOO_LONG = (
    'the prompt is longer than the context length currently available to the model; '
    'shorten the prompt, adjust the context length in settings, or use a model with a longer context length'
)


class FakeOllama:
    def __init__(self) -> None:
        self.model = MODEL
        self.digest = DIGEST
        self.version = '0.99.0'
        self.native_context: int | None = 32768
        self.capabilities = ['completion']
        self.answers: list[str] = []
        self.default_answer = 'ok'
        self.done_reason = 'stop'
        self.cuts_silently = False
        self.reported_prompt_tokens: int | None = None
        self.chat_reply: tuple[int, Any] | None = None
        self.redirect_to: str | None = None
        self.delay_s = 0.0
        self.requests: list[tuple[str, str, Any, dict[str, str]]] = []
        self._server = ThreadingHTTPServer(('127.0.0.1', 0), _handler(self))
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f'http://127.0.0.1:{self._server.server_address[1]}'

    def start(self) -> FakeOllama:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _chat_bodies(self) -> list[dict[str, Any]]:
        return [
            body for method, path, body, _headers in self.requests if method == 'POST' and path == '/api/chat'
        ]

    def questions(self) -> list[dict[str, Any]]:
        return [body for body in self._chat_bodies() if not _too_long(body)]

    def long_prompt_tests(self) -> list[dict[str, Any]]:
        return [body for body in self._chat_bodies() if _too_long(body)]

    def tags(self) -> dict[str, Any]:
        entry = {
            'name': self.model,
            'model': self.model,
            'digest': self.digest,
            'size': 1_200_000_000,
            'details': {'parameter_size': '1B', 'quantization_level': 'Q4_K_M'},
        }
        return {'models': [entry]}

    def show(self) -> dict[str, Any]:
        facts: dict[str, Any] = {'general.architecture': 'tiny'}
        if self.native_context is not None:
            facts['tiny.context_length'] = self.native_context
        return {'capabilities': self.capabilities, 'model_info': facts}

    def chat(self, body: dict[str, Any]) -> tuple[int, Any, dict[str, str]]:
        if self.delay_s:
            time.sleep(self.delay_s)
        if self.redirect_to is not None:
            return 302, {}, {'Location': self.redirect_to}
        tokens = _tokens(body)
        if _too_long(body):
            if body.get('truncate') is False and not self.cuts_silently:
                return 400, {'error': TOO_LONG}, {}
            tokens = _window(body) // 2
        elif self.chat_reply is not None:
            return self.chat_reply[0], self.chat_reply[1], {}
        elif self.reported_prompt_tokens is not None:
            tokens = self.reported_prompt_tokens
        content = self.answers.pop(0) if self.answers else self.default_answer
        reply = {
            'model': self.model,
            'message': {'role': 'assistant', 'content': content},
            'done': True,
            'done_reason': self.done_reason,
            'prompt_eval_count': tokens,
            'prompt_eval_cached_count': 0,
            'prompt_eval_duration': 2_000_000_000,
            'eval_count': max(1, len(content) // 4),
            'eval_duration': 4_000_000_000,
        }
        return 200, reply, {}


def _tokens(body: dict[str, Any]) -> int:
    text = ''.join(str(message.get('content', '')) for message in body.get('messages', []))
    return max(1, len(text) // 4)


def _window(body: dict[str, Any]) -> int:
    return int(body.get('options', {}).get('num_ctx', 0))


def _too_long(body: dict[str, Any]) -> bool:
    return _tokens(body) > _window(body)


def _handler(fake: FakeOllama) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _send(self, status: int, payload: Any, headers: dict[str, str] | None = None) -> None:
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode('utf-8')
            try:
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                pass

        def do_GET(self) -> None:
            fake.requests.append(('GET', self.path, None, dict(self.headers)))
            if self.path == '/api/tags':
                self._send(200, fake.tags())
            elif self.path == '/api/version':
                self._send(200, {'version': fake.version})
            else:
                self._send(404, {'error': 'not found'})

        def do_POST(self) -> None:
            length = int(self.headers.get('Content-Length', '0'))
            body = json.loads(self.rfile.read(length) or b'{}')
            fake.requests.append(('POST', self.path, body, dict(self.headers)))
            if self.path == '/api/show':
                self._send(200, fake.show())
            elif self.path == '/api/chat':
                status, payload, headers = fake.chat(body)
                self._send(status, payload, headers)
            else:
                self._send(404, {'error': 'not found'})

    return Handler
