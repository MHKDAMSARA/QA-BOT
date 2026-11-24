"""Tests for the scope file and for the client that can only reach the scope."""

from __future__ import annotations

import http.client
import socket
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from qa import apiclient, scope
from qa.apiclient import ScopeClient
from qa.scope import PROOF_PATH, Scope, ScopeError, Target, load_scope
from tests.demo_api import DemoApi

PROOF = "a-long-text-that-only-the-owner-knows"


@pytest.fixture
def api() -> Iterator[DemoApi]:
    server = DemoApi()
    server.route("GET", "/ok", json_body={"ok": True})
    yield server
    server.stop()


def _scope(*targets: dict[str, Any], **more: Any) -> Scope:
    return Scope(environment="test", target=[Target(**target) for target in targets], **more)


def _local(api: DemoApi, **more: Any) -> Scope:
    return _scope({"base_url": api.url}, **more)


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "scope.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _problem(tmp_path: Path, text: str) -> str:
    path = _write(tmp_path, text)
    with pytest.raises(ScopeError) as info:
        load_scope(path)
    message = str(info.value)
    assert str(path) in message and "\n" not in message
    return message


# ---- the scope file --------------------------------------------------------


def test_the_template_is_a_valid_scope_for_this_machine_only(tmp_path: Path) -> None:
    path = scope.write_template(tmp_path / "scope" / "shop.toml")
    found = load_scope(path)
    (target,) = found.target
    assert found.environment == "test" and found.deny == []
    assert (target.scheme, target.host, target.port, target.prefix) == ("http", "127.0.0.1", 8000, "")
    assert target.is_local and target.addresses == ["127.0.0.1"]
    assert (found.limits.requests_per_second, found.limits.max_requests) == (5, 500)
    with pytest.raises(ScopeError, match="already exists"):
        scope.write_template(path)
    with pytest.raises(ScopeError, match='Use "qa scope init"'):
        load_scope(tmp_path / "none.toml")


def test_a_target_on_another_machine_needs_addresses_and_a_proof(tmp_path: Path) -> None:
    text = (
        'environment = "staging"\n[[target]]\nbase_url = "https://Test.Example.org/api/"\n'
        f'addresses = ["203.0.113.7"]\nproof = "{PROOF}"\n'
    )
    (target,) = load_scope(_write(tmp_path, text)).target
    assert (target.scheme, target.host, target.port, target.prefix) == ("https", "test.example.org", 443, "/api")
    assert not target.is_local and target.origin == "https://test.example.org:443"
    shown = scope.describe(load_scope(_write(tmp_path, text)))
    assert "must point to 203.0.113.7" in shown and "a proof file is read before every run" in shown
    assert PROOF not in shown  # the proof text is never printed

    base = 'environment = "test"\n[[target]]\n'
    assert "needs addresses" in _problem(tmp_path, base + 'base_url = "https://test.example.org"\nproof = "' + PROOF + '"\n')
    assert "needs a proof text" in _problem(tmp_path, base + 'base_url = "https://test.example.org"\naddresses = ["203.0.113.7"]\n')
    assert "needs a proof text" in _problem(
        tmp_path, base + 'base_url = "https://test.example.org"\naddresses = ["203.0.113.7"]\nproof = "short"\n'
    )
    # A machine in your own network (also a VPN) may use plain http. A machine on the internet may not.
    load_scope(_write(tmp_path, base + f'base_url = "http://192.168.1.50:8000"\nproof = "{PROOF}"\n'))
    load_scope(_write(tmp_path, base + f'base_url = "http://100.64.0.9:8000"\nproof = "{PROOF}"\n'))
    assert "must use https" in _problem(tmp_path, base + f'base_url = "http://8.8.8.8"\nproof = "{PROOF}"\n')
    assert "must use https" in _problem(
        tmp_path, base + f'base_url = "http://test.example.org"\naddresses = ["8.8.8.8"]\nproof = "{PROOF}"\n'
    )


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ('environment = "production"\n[[target]]\nbase_url = "http://127.0.0.1"\n', "names production"),
        ('environment = "Live"\n[[target]]\nbase_url = "http://127.0.0.1"\n', "names production"),
        ('environment = "pre-prod"\n[[target]]\nbase_url = "http://127.0.0.1"\n', "names production"),
        ('environment = "test"\n', "target"),
        ('[[target]]\nbase_url = "http://127.0.0.1"\n', "environment"),
        ('environment = "test"\n[[target]]\nbase_url = "ftp://127.0.0.1"\n', "must start with http"),
        ('environment = "test"\n[[target]]\nbase_url = "http://user:hunter2@127.0.0.1"\n', "must not hold a user name"),
        ('environment = "test"\n[[target]]\nbase_url = "http://127.0.0.1/?debug=1"\n', "must not hold"),
        ('environment = "test"\n[[target]]\nbase_url = "http://127.0.0.1/a/../b"\n', "plain path"),
        ('environment = "test"\n[[target]]\nbase_url = "http://localhost"\naddresses = ["10.0.0.5"]\n', "localhost can only"),
        ('environment = "test"\n[[target]]\nbase_url = "http://127.0.0.1"\naddresses = ["10.0.0.5"]\n', "is an IP address already"),
        ('environment = "test"\n[[target]]\nbase_url = "http://169.254.169.254"\n', "cannot be a target"),
        ('environment = "test"\n[[target]]\nbase_url = "http://0.0.0.0"\n', "cannot be a target"),
        ('environment = "test"\n[[target]]\nbase_url = "http://127.0.0.1"\nallow_all = true\n', "target.0.allow_all"),
        ('environment = "test"\n[[target]]\nbase_url = "http://127.0.0.1"\n[limits]\nrequests_per_second = 5000\n', "limits"),
        ('environment = "test"\ndeny = ["127.*"]\n[[target]]\nbase_url = "http://127.0.0.1"\n', "is on your deny list"),
        (
            'environment = "test"\ndeny = ["*.Example.org"]\n[[target]]\nbase_url = "https://shop.example.org"\n'
            f'addresses = ["203.0.113.7"]\nproof = "{PROOF}"\n',
            "is on your deny list",
        ),
        ("environment = ", "is not valid TOML"),
    ],
)
def test_a_scope_that_is_not_safe_or_not_valid_is_refused(tmp_path: Path, text: str, words: str) -> None:
    message = _problem(tmp_path, text)
    assert words in message and "hunter2" not in message


def test_names_that_only_look_like_production_are_fine() -> None:
    for name in ("test", "staging", "dev", "olive", "reproduce", "delivery-test"):
        assert _scope({"base_url": "http://127.0.0.1"}).model_copy(update={"environment": name})
        Scope(environment=name, target=[Target(base_url="http://127.0.0.1")])


def test_the_file_name_of_a_scope(tmp_path: Path) -> None:
    path = scope.scope_file(tmp_path, "my shop/../x")
    assert path.parent == tmp_path and path.suffix == ".toml" and "/" not in path.name and " " not in path.name


# ---- the client: where a request can go ------------------------------------


def test_a_request_goes_to_the_target_and_carries_what_was_given(api: DemoApi) -> None:
    api.route("POST", "/api/items", 201, json_body={"id": 7})
    found = _scope({"base_url": api.url + "/api"})
    client = ScopeClient(found)
    answer = client.request(
        found.target[0], "POST", "/items", query=[("page", "2"), ("q", "a b")], headers={"X-Test": "yes"}, body=b'{"name": "x"}'
    )
    assert (answer.status, answer.text, answer.error, answer.cut) == (201, '{"id": 7}', "", False)
    assert answer.headers["content-type"] == "application/json" and answer.seconds >= 0
    (seen,) = api.requests
    assert (seen.method, seen.path, seen.body) == ("POST", "/api/items?page=2&q=a+b", b'{"name": "x"}')
    assert seen.headers["Host"] == f"127.0.0.1:{api.port}" and seen.headers["X-Test"] == "yes"
    assert seen.headers["User-Agent"] == apiclient.USER_AGENT and seen.headers["Content-Length"] == "13"
    assert client.requests_sent == 1


@pytest.mark.parametrize(
    "path",
    ["ok", "http://127.0.0.1/ok", "/../admin", "/a/%2e%2e/admin", "/a/./b", "/ok?x=1", "/ok#x", "/a b", "/a\\b", "/a\r\nX: 1", ""],
)
def test_a_path_cannot_leave_the_target(api: DemoApi, path: str) -> None:
    found = _local(api)
    with pytest.raises(ScopeError):
        ScopeClient(found).request(found.target[0], "GET", path)
    assert api.requests == []


def test_only_targets_of_the_scope_and_only_known_methods(api: DemoApi) -> None:
    found = _local(api)
    client = ScopeClient(found)
    stranger = Target(base_url=api.url)  # the same address, but not an entry of this scope
    with pytest.raises(ScopeError, match="not in the scope file"):
        client.request(stranger, "GET", "/ok")
    with pytest.raises(ScopeError, match="is not allowed"):
        client.request(found.target[0], "CONNECT", "/ok")
    for name, value in (("Host", "evil.example"), ("Content-Length", "0"), ("X-Test", "a\r\nHost: evil.example")):
        with pytest.raises(ScopeError, match="cannot be set by a test"):
            client.request(found.target[0], "GET", "/ok", headers={name: value})
    assert api.requests == [] and client.requests_sent == 0


def test_a_name_must_point_to_an_address_of_the_scope(api: DemoApi) -> None:
    found = _scope({"base_url": f"http://api.test:{api.port}", "addresses": ["127.0.0.1"]})
    target = found.target[0]
    lookups: list[str] = []

    def resolver(answers: list[str]) -> Any:
        def resolve(host: str, port: int, **_kwargs: Any) -> list[Any]:
            lookups.append(host)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in answers]

        return resolve

    for answers in (["10.0.0.5"], ["127.0.0.1", "10.0.0.5"], ["169.254.169.254"], []):
        with pytest.raises(ScopeError, match="No request was sent"):
            ScopeClient(found, resolve=resolver(answers)).request(target, "GET", "/ok")

    def fails(*_args: Any, **_kwargs: Any) -> list[Any]:
        raise socket.gaierror("no such name")

    with pytest.raises(ScopeError, match="cannot be looked up"):
        ScopeClient(found, resolve=fails).request(target, "GET", "/ok")
    assert api.requests == []

    lookups.clear()
    client = ScopeClient(found, resolve=resolver(["127.0.0.1"]))
    assert client.request(target, "GET", "/ok").status == 200
    assert client.request(target, "GET", "/ok").status == 200
    assert lookups == ["api.test"]  # looked up once, then the checked address is used
    assert api.requests[0].headers["Host"] == f"api.test:{api.port}"  # the server still sees the name


def test_a_redirect_is_not_followed(api: DemoApi) -> None:
    other = DemoApi()
    try:
        api.route("GET", "/moved", 302, headers={"Location": other.url + "/secret"})
        found = _local(api)
        answer = ScopeClient(found).request(found.target[0], "GET", "/moved")
        assert answer.status == 302 and answer.headers["location"] == other.url + "/secret"
        assert other.requests == []
    finally:
        other.stop()


def test_no_proxy_of_the_environment_is_used(api: DemoApi, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    found = _local(api)
    assert ScopeClient(found).request(found.target[0], "GET", "/ok").status == 200


# ---- the client: a target on another machine --------------------------------


@pytest.fixture
def far(api: DemoApi, monkeypatch: pytest.MonkeyPatch) -> tuple[Scope, list[tuple[str, int]]]:
    """A scope with a target "on another machine". Its connections are led to the demo server."""
    connections: list[tuple[str, int]] = []
    real_connect = socket.create_connection

    def connect(address: tuple[str, int], *_args: Any, **_kwargs: Any) -> socket.socket:
        connections.append(address)
        return real_connect(("127.0.0.1", api.port), timeout=5)

    # http.client takes socket.create_connection when a connection object is made.
    monkeypatch.setattr(socket, "create_connection", connect)
    assert http.client.HTTPConnection("192.168.50.7")._create_connection is connect
    found = _scope({"base_url": "http://192.168.50.7:8000/api", "proof": PROOF})
    return found, connections


def test_no_request_before_the_proof_file_was_read(api: DemoApi, far: tuple[Scope, list[tuple[str, int]]]) -> None:
    found, connections = far
    target = found.target[0]
    client = ScopeClient(found)
    with pytest.raises(ScopeError, match="has not shown its proof file yet"):
        client.request(target, "GET", "/ok")
    assert api.requests == [] and connections == []

    api.route("GET", PROOF_PATH, body=(PROOF + "\n").encode())
    api.route("GET", "/api/ok", json_body={"ok": True})
    client.prove(target)
    assert api.paths() == [f"GET {PROOF_PATH}"]  # at the root of the host, not behind /api
    assert client.request(target, "GET", "/ok").status == 200
    client.prove(target)  # already shown: it is not read again
    assert api.paths() == [f"GET {PROOF_PATH}", "GET /api/ok"]
    assert set(connections) == {("192.168.50.7", 8000)}  # every connection went to the address of the scope


@pytest.mark.parametrize(("status", "body"), [(404, b"not found"), (200, b"another text"), (200, b""), (500, PROOF.encode())])
def test_a_wrong_or_missing_proof_file_stops_every_request(
    api: DemoApi, far: tuple[Scope, list[tuple[str, int]]], status: int, body: bytes
) -> None:
    found, _connections = far
    target = found.target[0]
    api.route("GET", PROOF_PATH, status, body=body)
    client = ScopeClient(found)
    with pytest.raises(ScopeError) as info:
        client.prove(target)
    assert "is missing or has another text" in str(info.value) and PROOF not in str(info.value)
    with pytest.raises(ScopeError, match="has not shown its proof file yet"):
        client.request(target, "GET", "/ok")
    assert api.paths() == [f"GET {PROOF_PATH}"]


def test_a_target_on_this_machine_needs_no_proof(api: DemoApi) -> None:
    found = _local(api)
    client = ScopeClient(found)
    client.prove(found.target[0])
    assert api.requests == []


# ---- the client: limits and problems ----------------------------------------


def test_the_limits_of_the_scope_hold(api: DemoApi) -> None:
    found = _local(api, limits={"requests_per_second": 4, "max_requests": 3})
    now = [100.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(round(seconds, 3))
        now[0] += seconds

    client = ScopeClient(found, sleep=sleep, clock=lambda: now[0])
    for _ in range(3):
        assert client.request(found.target[0], "GET", "/ok").status == 200
    assert slept == [0.25, 0.25]  # 4 per second: a quarter of a second between two requests
    with pytest.raises(ScopeError, match="The limit of 3 requests for one run is reached."):
        client.request(found.target[0], "GET", "/ok")
    assert len(api.requests) == 3 and client.requests_sent == 3


def test_no_answer_is_a_result_not_an_error(api: DemoApi, monkeypatch: pytest.MonkeyPatch) -> None:
    api.route("GET", "/slow", json_body={}, delay_s=1.5)
    api.route("GET", "/big", body=b"x" * 5000)
    found = _local(api)
    slow = ScopeClient(found, timeout_s=0.3).request(found.target[0], "GET", "/slow")
    assert (slow.status, slow.error) == (0, "timeout") and 0.2 < slow.seconds < 1.4

    monkeypatch.setattr(apiclient, "MAX_BODY_BYTES", 1000)
    big = ScopeClient(found).request(found.target[0], "GET", "/big")
    assert big.status == 200 and len(big.body) == 1000 and big.cut

    with closing(socket.socket()) as free:
        free.bind(("127.0.0.1", 0))
        closed_port = free.getsockname()[1]
    gone = _scope({"base_url": f"http://127.0.0.1:{closed_port}"})
    answer = ScopeClient(gone, timeout_s=5).request(gone.target[0], "GET", "/ok")
    assert (answer.status, answer.error) == (0, "refused")
