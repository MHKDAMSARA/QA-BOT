from __future__ import annotations

import hmac
import http.client
import ipaddress
import socket
import ssl
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from qa.scope import LOCALHOST, PROOF_PATH, LimitReached, Scope, ScopeError, Target

METHODS = ('GET', 'HEAD', 'OPTIONS', 'POST', 'PUT', 'PATCH', 'DELETE')
MAX_BODY_BYTES = 1024 * 1024
MAX_PATH_CHARS = 2000
USER_AGENT = 'qa-api-test'
_FIXED_HEADERS = frozenset(
    {'host', 'content-length', 'transfer-encoding', 'connection', 'proxy-authorization'}
)

Resolver = Callable[..., list[Any]]


@dataclass(frozen=True)
class ApiResponse:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b''
    cut: bool = False
    seconds: float = 0.0
    error: str = ''

    @property
    def text(self) -> str:
        return self.body.decode('utf-8', 'replace')


class _PinnedHttps(http.client.HTTPSConnection):
    def __init__(self, address: str, port: int, name: str, timeout: float, context: ssl.SSLContext) -> None:
        super().__init__(address, port, timeout=timeout, context=context)
        self._name = name
        self._tls = context

    def connect(self) -> None:
        sock = socket.create_connection((self.host, self.port), self.timeout)
        self.sock = self._tls.wrap_socket(sock, server_hostname=self._name)


def _ipv4_first(address: str) -> tuple[int, str]:
    return (ipaddress.ip_address(address).version, address)


def tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    try:
        import certifi

        context.load_verify_locations(certifi.where())
    except (ImportError, OSError, ssl.SSLError):
        pass
    return context


def _is_address(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def _check_path(path: str) -> str:
    if (
        not path.startswith('/')
        or len(path) > MAX_PATH_CHARS
        or '\\' in path
        or any(ord(ch) < 33 for ch in path)
    ):
        raise ScopeError('A request path must start with / and must be a plain path.')
    for part in path.split('/'):
        if urllib.parse.unquote(part) in ('.', '..'):
            raise ScopeError('A request path must not go up with dots.')
    if '?' in path or '#' in path:
        raise ScopeError('A request path must not hold a question mark or a #. Give the query apart.')
    return path


class ScopeClient:
    def __init__(
        self,
        scope: Scope,
        *,
        timeout_s: float = 10.0,
        resolve: Resolver = socket.getaddrinfo,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._scope = scope
        self._timeout = timeout_s
        self._resolve = resolve
        self._sleep = sleep
        self._clock = clock
        self._pinned: dict[int, str] = {}
        self._proven: set[int] = set()
        self._read_only: set[int] = set()
        self._last_start: float | None = None
        self.requests_sent = 0

    @property
    def scope(self) -> Scope:
        return self._scope

    def _index(self, target: Target) -> int:
        for index, known in enumerate(self._scope.target):
            if known is target:
                return index
        raise ScopeError('This target is not in the scope file.')

    def pin(self, target: Target) -> str:
        index = self._index(target)
        if index in self._pinned:
            return self._pinned[index]
        if _is_address(target.host):
            found = [target.host]
        else:
            try:
                answers = self._resolve(target.host, target.port, type=socket.SOCK_STREAM)
            except OSError:
                raise ScopeError(
                    f'The name {target.host} cannot be looked up. No request was sent.'
                ) from None
            found = sorted({str(answer[4][0]).split('%')[0] for answer in answers}, key=_ipv4_first)
        if not found:
            raise ScopeError(f'The name {target.host} points to no address. No request was sent.')
        for address in found:
            if target.host == LOCALHOST and not target.addresses:
                allowed = ipaddress.ip_address(address).is_loopback
            else:
                allowed = str(ipaddress.ip_address(address)) in target.addresses
            if not allowed:
                raise ScopeError(
                    f'The name {target.host} points to an address that is not in the scope file. No request was sent.'
                )
        self._pinned[index] = found[0]
        return found[0]

    def prove(self, target: Target) -> None:
        index = self._index(target)
        if target.is_local or index in self._proven:
            return
        answer = self._send(target, 'GET', PROOF_PATH, (), {}, None, with_prefix=False)
        found = answer.text.strip()
        if answer.status != 200 or not hmac.compare_digest(
            found.encode('utf-8'), target.proof.encode('utf-8')
        ):
            raise ScopeError(
                f'The proof file on {target.origin} is missing or has another text ({PROOF_PATH}). '
                'So this target is not tested.'
            )
        self._proven.add(index)

    def read_only_without_proof(self, target: Target) -> None:
        self._proven.add(self._index(target))
        self._read_only.add(self._index(target))

    def request(
        self,
        target: Target,
        method: str,
        path: str,
        *,
        query: Sequence[tuple[str, str]] = (),
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
    ) -> ApiResponse:
        index = self._index(target)
        if not target.is_local and index not in self._proven:
            raise ScopeError(
                f'The target {target.origin} has not shown its proof file yet. No request was sent.'
            )
        if index in self._read_only and method not in ('GET', 'HEAD'):
            raise ScopeError('This site is not yours, so it only gets requests that read.')
        return self._send(target, method, path, query, headers or {}, body)

    def _send(
        self,
        target: Target,
        method: str,
        path: str,
        query: Sequence[tuple[str, str]],
        headers: Mapping[str, str],
        body: bytes | None,
        with_prefix: bool = True,
    ) -> ApiResponse:
        if method not in METHODS:
            raise ScopeError(f'The method {method[:20]} is not allowed.')
        url_path = (target.prefix if with_prefix else '') + _check_path(path)
        if query:
            url_path += '?' + urllib.parse.urlencode(list(query))
        sent: dict[str, str] = {'User-Agent': USER_AGENT, 'Accept': 'application/json, */*;q=0.5'}
        for name, value in headers.items():
            if name.lower() in _FIXED_HEADERS or any(ch in '\r\n\0' for ch in name + value):
                raise ScopeError(f'The header {name[:40]} cannot be set by a test.')
            sent[name] = value
        host = f'[{target.host}]' if ':' in target.host else target.host
        default_port = 443 if target.scheme == 'https' else 80
        sent['Host'] = host if target.port == default_port else f'{host}:{target.port}'
        sent['Connection'] = 'close'
        address = self.pin(target)
        self._wait_for_turn()
        return self._exchange(target, address, method, url_path, sent, body)

    def _wait_for_turn(self) -> None:
        limits = self._scope.limits
        if self.requests_sent >= limits.max_requests:
            raise LimitReached(f'The limit of {limits.max_requests} requests for one run is reached.')
        now = self._clock()
        if self._last_start is not None:
            wait = self._last_start + 1.0 / limits.requests_per_second - now
            if wait > 0:
                self._sleep(wait)
                now += wait
        self._last_start = now
        self.requests_sent += 1

    def _exchange(
        self,
        target: Target,
        address: str,
        method: str,
        url_path: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> ApiResponse:
        connection: http.client.HTTPConnection
        if target.scheme == 'https':
            connection = _PinnedHttps(address, target.port, target.host, self._timeout, tls_context())
        else:
            connection = http.client.HTTPConnection(address, target.port, timeout=self._timeout)
        start = self._clock()
        try:
            connection.putrequest(method, url_path, skip_host=True, skip_accept_encoding=True)
            for name, value in headers.items():
                connection.putheader(name, value)
            if body is not None:
                connection.putheader('Content-Length', str(len(body)))
            connection.endheaders(body)
            answer = connection.getresponse()
            data = answer.read(MAX_BODY_BYTES + 1)
            found = {name.lower(): value for name, value in answer.getheaders()}
            return ApiResponse(
                status=int(answer.status),
                headers=found,
                body=data[:MAX_BODY_BYTES],
                cut=len(data) > MAX_BODY_BYTES,
                seconds=self._clock() - start,
            )
        except TimeoutError:
            return ApiResponse(status=0, seconds=self._clock() - start, error='timeout')
        except ConnectionRefusedError:
            return ApiResponse(status=0, seconds=self._clock() - start, error='refused')
        except ssl.SSLError:
            return ApiResponse(status=0, seconds=self._clock() - start, error='tls')
        except (OSError, http.client.HTTPException, ValueError):
            return ApiResponse(status=0, seconds=self._clock() - start, error='no answer')
        finally:
            connection.close()
