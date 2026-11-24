"""Tests for the API tests: the contract reader, the shape check, your examples,
the checks on every answer, and the replay. A small demo API is the test system."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from qa import apitest, jsonshape
from qa.apiclient import ScopeClient
from qa.apitest import ApiCase, ApiTestError, Values, contract_cases, example_case, load_examples, run_cases
from qa.models import FindingKind, ProofLevel, Severity
from qa.openapi import ContractError, load_contract, read_contract
from qa.scope import Scope, Target
from tests.demo_api import DemoApi, Seen

BASKET = {
    "type": "object",
    "required": ["id", "items", "total"],
    "properties": {
        "id": {"type": "integer"},
        "items": {"type": "array", "items": {"$ref": "#/components/schemas/Item"}},
        "total": {"type": "number", "minimum": 0},
        "note": {"type": "string", "nullable": True},
    },
    "additionalProperties": False,
}
CONTRACT = {
    "openapi": "3.0.3",
    "info": {"title": "Demo shop", "version": "1"},
    "paths": {
        "/health": {"get": {"responses": {"200": {"description": "ok"}}}},
        "/baskets/{id}": {
            "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}, "example": 1}],
            "get": {
                "responses": {
                    "200": {"description": "a basket", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Basket"}}}},
                    "404": {"description": "no such basket"},
                }
            },
            "delete": {"responses": {"204": {"description": "gone"}}},
        },
        "/items": {
            "get": {
                "parameters": [
                    {"name": "kind", "in": "query", "required": True, "schema": {"type": "string", "enum": ["food", "tools"]}},
                    {"name": "page", "in": "query", "schema": {"type": "integer"}},
                ],
                "responses": {"200": {"description": "items", "content": {"application/json": {"schema": {"type": "array"}}}}},
            },
            "post": {"requestBody": {"content": {"application/json": {}}}, "responses": {"201": {"description": "made"}}},
        },
        "/users/{name}": {"get": {"responses": {"200": {"description": "a user"}}}},
    },
    "components": {
        "schemas": {
            "Basket": BASKET,
            "Item": {"type": "object", "required": ["name", "price"], "properties": {"name": {"type": "string"}, "price": {"type": "number"}}},
        }
    },
}
GOOD_BASKET = {"id": 1, "items": [{"name": "tea", "price": 2.5}], "total": 2.5}


@pytest.fixture
def api() -> Iterator[DemoApi]:
    server = DemoApi()
    server.route("GET", "/health", json_body={"ok": True})
    server.route("GET", "/baskets/1", json_body=GOOD_BASKET)
    server.route("GET", "/items", json_body=[])
    server.route("GET", "/users/test", json_body={"name": "test"})
    yield server
    server.stop()


def _client(api: DemoApi, **limits: Any) -> tuple[ScopeClient, Target]:
    scope = Scope(environment="test", target=[Target(base_url=api.url)], limits={"requests_per_second": 100, **limits})
    return ScopeClient(scope, timeout_s=0.5), scope.target[0]


def _contract() -> Any:
    return read_contract(json.loads(json.dumps(CONTRACT)))


def _run(api: DemoApi, cases: list[ApiCase], values: Values | None = None, **options: Any) -> apitest.ApiOutput:
    client, target = _client(api)
    return run_cases(client, target, cases, values or Values({}), slow_s=0.3, timeout_s=0.5, **options)


def _examples(tmp_path: Path, text: str) -> list[apitest.Example]:
    path = tmp_path / "api-examples.toml"
    path.write_text(text, encoding="utf-8")
    return load_examples(path)


def _example(**fields: Any) -> apitest.Example:
    return apitest.Example.model_validate({"name": "an example", "path": "/baskets/1", "expect_status": 200, **fields})


# ---- the shape check -------------------------------------------------------


def test_the_shape_check_finds_the_first_difference() -> None:
    def problem(value: Any, schema: Any = BASKET) -> str | None:
        return jsonshape.problem(value, schema, CONTRACT)

    assert problem(GOOD_BASKET) is None
    assert problem({**GOOD_BASKET, "note": None}) is None  # nullable
    assert problem({"id": 1, "items": []}) == 'the answer has no "total"'
    assert problem({**GOOD_BASKET, "total": "2.5"}) == "the answer.total must be a number, but it is a string"
    assert problem({**GOOD_BASKET, "total": -1}) == "the answer.total is smaller than 0"
    assert problem({**GOOD_BASKET, "id": True}) == "the answer.id must be an integer, but it is a boolean"
    assert problem({**GOOD_BASKET, "id": 1.0}) is None  # 1.0 is an integer in JSON
    assert problem({**GOOD_BASKET, "debug": 1}) == 'the answer has "debug", which the contract does not allow'
    assert problem({**GOOD_BASKET, "items": [{"name": "tea"}]}) == 'the answer.items[0] has no "price"'  # through a $ref
    assert problem([1, 2], {"type": "object"}) == "the answer must be an object, but it is a list"
    assert problem("x", {"type": ["string", "null"]}) is None and problem(None, {"type": ["string", "null"]}) is None
    assert problem(1, {"enum": [True, "a"]}) == "the answer is not one of the allowed values"  # true is not 1
    assert problem("b", {"anyOf": [{"type": "integer"}, {"enum": ["a"]}]}) == "the answer fits none of the allowed forms"
    assert problem("abc", {"type": "string", "maxLength": 2}) == "the answer is longer than 2 characters"
    assert problem([1, 2, 3], {"maxItems": 2}) == "the answer has more than 2 entries"
    assert problem({"a": 1}, {"additionalProperties": {"type": "string"}}) == "the answer.a must be a string, but it is an integer"


def test_what_the_shape_check_does_not_know_is_skipped_not_guessed() -> None:
    assert jsonshape.problem("no-date", {"type": "string", "format": "date", "pattern": "^[0-9]+$"}) is None
    assert jsonshape.problem(1, {"$ref": "#/components/schemas/Missing"}, CONTRACT) is None
    assert jsonshape.problem(1, {"$ref": "https://example.org/schema.json"}, CONTRACT) is None
    loop = {"components": {"schemas": {"Node": {"type": "object", "properties": {"next": {"$ref": "#/components/schemas/Node"}}}}}}
    deep: Any = {}
    for _ in range(100):
        deep = {"next": deep}
    assert jsonshape.problem(deep, {"$ref": "#/components/schemas/Node"}, loop) is None  # ends, does not loop for ever


# ---- the contract ----------------------------------------------------------


def test_the_contract_is_read_into_operations() -> None:
    contract = _contract()
    labels = [operation.label for operation in contract.operations]
    assert labels == ["GET /health", "GET /baskets/{id}", "DELETE /baskets/{id}", "GET /items", "POST /items", "GET /users/{name}"]
    basket = contract.operations[1]
    (param,) = basket.params
    assert (param.name, param.where, param.required, param.example, param.has_example) == ("id", "path", True, 1, True)
    assert basket.documented(200) == (True, {"$ref": "#/components/schemas/Basket"})
    assert basket.documented(404) == (True, None) and basket.documented(500) == (False, None)
    assert basket.matches("/baskets/7") and not basket.matches("/baskets/7/items") and not basket.matches("/baskets/")
    assert contract.operations[4].has_body and contract.title == "Demo shop"


@pytest.mark.parametrize(
    ("document", "words"),
    [
        ([], "is not a JSON object"),
        ({"swagger": "2.0", "paths": {}}, "OpenAPI 2"),
        ({"paths": {}}, 'no line "openapi"'),
        ({"openapi": "3.1.0"}, 'no "paths"'),
    ],
)
def test_a_contract_that_cannot_be_used_gives_one_sentence(document: Any, words: str) -> None:
    with pytest.raises(ContractError) as info:
        read_contract(document)
    assert words in str(info.value)


def test_the_contract_file_must_be_json(tmp_path: Path) -> None:
    path = tmp_path / "openapi.json"
    with pytest.raises(ContractError, match="is not in the commit"):
        load_contract(path)
    path.write_text("openapi: 3.0.3\npaths: {}\n", encoding="utf-8")
    with pytest.raises(ContractError, match="A YAML contract must be changed to JSON first"):
        load_contract(path)
    path.write_text(json.dumps(CONTRACT), encoding="utf-8")
    assert len(load_contract(path).operations) == 6


def test_only_operations_that_read_are_called_from_the_contract() -> None:
    cases, left_out = contract_cases(_contract())
    assert left_out == 2  # DELETE /baskets/{id} and POST /items change data
    by_label = {case.label: case for case in cases}
    assert list(by_label) == ["GET /health", "GET /baskets/{id}", "GET /items", "GET /users/{name}"]
    basket = by_label["GET /baskets/{id}"]
    assert (basket.path, basket.invented, basket.template) == ("/baskets/1", False, "/baskets/{id}")  # the example of the contract
    items = by_label["GET /items"]
    assert items.query == [("kind", "food")] and not items.invented  # the first allowed value, and no optional parameter
    user = by_label["GET /users/{name}"]
    assert (user.path, user.invented) == ("/users/test", True)  # nothing says what a name is: the tool made one up
    assert basket.shown == "GET /baskets/1" and all(case.headers == {} for case in cases)


def test_headers_of_qa_toml_go_with_every_request_and_are_not_in_the_evidence(api: DemoApi) -> None:
    document = json.loads(json.dumps(CONTRACT))
    key_param = {"name": "X-Api-Key", "in": "header", "required": True, "schema": {"type": "string"}}
    trace_param = {"name": "X-Trace", "in": "header", "required": True, "schema": {"type": "string"}, "example": "t1"}
    document["paths"]["/health"]["get"]["parameters"] = [key_param, trace_param]
    cases, _left = contract_cases(read_contract(document), ["x-api-key"])
    health = cases[0]
    # The contract asks for both headers. qa.toml gives the key, so the tool does not make one up.
    assert health.headers == {"X-Trace": "t1"} and not health.invented
    api.route("GET", "/health", 500, json_body={"error": "boom"})
    values = Values({"QA_TEST_API_KEY": "key-123-secret"})
    output = _run(api, [health], values, headers={"X-Api-Key": "${QA_TEST_API_KEY}"}, replay=0)
    seen = api.requests[0].headers
    assert seen["X-Api-Key"] == "key-123-secret" and seen["X-Trace"] == "t1"
    (finding,) = output.findings
    assert "key-123" not in f"{finding.message} {finding.snippet}"
    # A value of the environment that is not set: nothing is sent, and it is said.
    output = _run(api, [health], Values({}), headers={"X-Api-Key": "${QA_TEST_API_KEY}"})
    assert len(api.requests) == 1
    assert [note.reason for note in output.not_tested] == ["GET /health was not sent. The value QA_TEST_API_KEY is not set."]


# ---- your examples ---------------------------------------------------------


def test_examples_are_read_from_the_file(tmp_path: Path) -> None:
    examples = _examples(
        tmp_path,
        '[[example]]\nname = "an empty basket costs nothing"\npath = "/baskets/1"\nexpect_status = 200\n'
        "expect_json = { total = 0 }\n"
        '[[example]]\nname = "add an item"\nmethod = "post"\npath = "/items"\njson = { name = "tea", price = 2.5 }\n'
        'headers = { X-Api-Key = "${QA_TEST_KEY}" }\nexpect_status = 201\nexpect_has = ["id"]\n',
    )
    first, second = examples
    assert (first.method, first.expect_json, first.body) == ("GET", {"total": 0}, None)
    assert (second.method, second.body, second.expect_has) == ("post", {"name": "tea", "price": 2.5}, ["id"])
    assert load_examples.__doc__ and _examples(tmp_path, "") == []


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ('[[example]]\nname = "x"\npath = "/a"\n', "example.0.expect_status"),
        ('[[example]]\nname = "x"\npath = "/a"\nexpect_status = 200\nhost = "evil.example"\n', "example.0.host"),
        ('[[example]]\nname = "x"\npath = "/a"\nexpect_status = 200\nmethod = "CONNECT"\n', "a method that is not allowed"),
        ("[[example", "is not valid TOML"),
    ],
)
def test_a_bad_examples_file_gives_one_sentence(tmp_path: Path, text: str, words: str) -> None:
    with pytest.raises(ApiTestError) as info:
        _examples(tmp_path, text)
    assert words in str(info.value) and "\n" not in str(info.value)
    with pytest.raises(ApiTestError, match="is not in the commit"):
        load_examples(tmp_path / "none.toml")


def test_values_of_the_environment_need_the_test_prefix_and_never_show_up(api: DemoApi) -> None:
    api.route("POST", "/login", json_body={"hello": "test-user", "token": "tok-s3cr3t-value"})
    values = Values({"QA_TEST_USER": "test-user", "QA_TEST_PASSWORD": "s3cr3t-value", "AWS_SECRET_ACCESS_KEY": "real-key"})
    example = _example(
        name="login",
        method="POST",
        path="/login",
        json={"user": "${QA_TEST_USER}", "password": "${QA_TEST_PASSWORD}"},
        headers={"X-Key": "${QA_TEST_PASSWORD}"},
        expect_status=200,
        expect_json={"hello": "nobody"},
    )
    case = example_case(example, values)
    assert json.loads(case.body or b"") == {"user": "test-user", "password": "s3cr3t-value"}  # the real values are sent
    assert case.headers["X-Key"] == "s3cr3t-value"
    assert "s3cr3t" not in case.shown and "${QA_TEST_PASSWORD}" in case.shown  # the evidence has the names

    (finding,) = _run(api, [case], values).findings
    stored = f"{finding.message}\n{finding.snippet}\n{finding.path}\n{finding.rule_id}"
    assert "s3cr3t" not in stored and "test-user" not in stored
    assert 'must be "nobody", but it is "${QA_TEST_USER}"' in finding.message  # the answer gave the value back
    assert "tok-${QA_TEST_PASSWORD}" in (finding.snippet or "")

    # A name without the prefix is refused: a commit cannot make the tool send one of your real keys.
    for field in ({"path": "/x/${AWS_SECRET_ACCESS_KEY}"}, {"headers": {"X": "${AWS_SECRET_ACCESS_KEY}"}}, {"json": {"k": ["${HOME}"]}}):
        with pytest.raises(ApiTestError, match="Only a value whose name starts with QA_TEST_"):
            example_case(_example(**field), values)
    with pytest.raises(apitest._Missing):
        example_case(_example(path="/x/${QA_TEST_NOT_SET}"), values)
    assert example_case(_example(path="/x/${QA_TEST_USER}"), Values({"QA_TEST_USER": "a/b c"})).path == "/x/a%2Fb%20c"


# ---- the checks on an answer ------------------------------------------------


def test_a_server_error_is_found_replayed_and_reproduced(api: DemoApi) -> None:
    api.route("GET", "/baskets/1", 500, json_body={"error": "division by zero"})
    cases, _left = contract_cases(_contract(), {})
    output = _run(api, cases)
    (finding,) = output.findings
    assert (finding.kind, finding.tool, finding.rule_id) == (FindingKind.API, "api", "api.server-error")
    assert (finding.severity, finding.proof_level, finding.path) == (Severity.HIGH, ProofLevel.REPRODUCED, "GET /baskets/{id}")
    assert finding.message == (
        "GET /baskets/{id} answered with status 500: a server error. It failed again in 3 of 3 replays."
    )
    assert finding.snippet is not None and finding.snippet.startswith("GET /baskets/1\nanswer: status 500 after ")
    assert finding.snippet.endswith('{"error": "division by zero"}')
    assert api.paths().count("GET /baskets/1") == 4  # the first request and 3 replays
    assert (output.cases, output.sent, output.failed, output.reproduced) == (4, 4, 1, 1) and output.not_tested == []
    # The same problem has the same ID in the next run: it is not "new" again.
    assert _run(api, cases).findings[0].fingerprint == finding.fingerprint


def test_a_failure_that_does_not_come_again_is_not_reproduced(api: DemoApi) -> None:
    calls = [0]

    def sometimes(_seen: Seen) -> tuple[int, bytes]:
        calls[0] += 1
        return (500, b"{}") if calls[0] in (1, 3) else (200, json.dumps(GOOD_BASKET).encode())

    api.route("GET", "/baskets/1", handler=sometimes, headers={"Content-Type": "application/json"})
    cases, _left = contract_cases(_contract(), {})
    (finding,) = _run(api, cases).findings
    assert finding.proof_level is ProofLevel.TOOL_REPORTED
    assert finding.message.endswith("In the replays it failed 1 of 3 times.")
    calls[0] = 0
    (finding,) = _run(api, cases, replay=0).findings  # with no replay nothing is "reproduced"
    assert finding.proof_level is ProofLevel.TOOL_REPORTED and finding.message.endswith("It was not sent again.")


def test_an_answer_that_does_not_fit_the_contract(api: DemoApi) -> None:
    cases, _left = contract_cases(_contract(), {})

    def findings() -> list[tuple[str, str]]:
        return [(f.rule_id, f.message.split(" It failed again")[0]) for f in _run(api, cases).findings]

    api.route("GET", "/baskets/1", json_body={**GOOD_BASKET, "total": "2.5"})
    assert findings() == [
        ("api.wrong-shape", "GET /baskets/{id} answered 200, but the answer does not fit the contract: "
                            "the answer.total must be a number, but it is a string.")
    ]  # fmt: skip
    api.route("GET", "/baskets/1", body=b"<html>oops</html>")
    assert findings() == [("api.wrong-shape", "GET /baskets/{id} answered 200, but the answer cannot be checked: it is not JSON.")]
    api.route("GET", "/baskets/1", 302, headers={"Location": "/login"})
    assert findings() == [
        ("api.undocumented-status", "GET /baskets/{id} answered with status 302. The contract does not name this status for it.")
    ]
    api.route("GET", "/baskets/1", 404, json_body={"error": "no basket"})
    assert findings() == []  # 404 is in the contract, and it has no schema to check


def test_a_made_up_value_that_is_not_found_is_no_finding(api: DemoApi) -> None:
    del api.routes[("GET", "/users/test")]  # the demo API has no user "test": 404, which the contract does not name
    cases, _left = contract_cases(_contract(), {})
    assert _run(api, cases).findings == []
    api.route("GET", "/users/test", 500)
    assert [finding.rule_id for finding in _run(api, cases).findings] == ["api.server-error"]  # a server error always counts


def test_slow_answers_and_no_answer(api: DemoApi) -> None:
    api.route("GET", "/health", json_body={"ok": True}, delay_s=0.4)  # slower than the limit of 0.3 s
    api.route("GET", "/items", json_body=[], delay_s=1.0)  # slower than the time limit of 0.5 s
    cases, _left = contract_cases(_contract(), {})
    found = {finding.rule_id: finding for finding in _run(api, cases, replay=1).findings}
    assert set(found) == {"api.slow", "api.no-answer"}
    assert found["api.slow"].severity is Severity.LOW and "The limit is 0.3." in found["api.slow"].message
    assert found["api.no-answer"].message.startswith("GET /items gave no answer in 0.5 seconds.")
    assert found["api.no-answer"].snippet == "GET /items?kind=food\nno answer (timeout) after 0.50 s" or "no answer (timeout)" in (
        found["api.no-answer"].snippet or ""
    )


def test_an_example_says_what_is_right(api: DemoApi) -> None:
    api.route("GET", "/baskets/1", json_body={"id": 1, "items": [{"name": "tea", "price": 2.5}], "total": 3.0})
    api.route("POST", "/items", 201, json_body={"id": 9})

    def messages(*examples: apitest.Example) -> list[str]:
        cases = [example_case(example, Values({}), _contract()) for example in examples]
        return [finding.message.split(" It failed again")[0] for finding in _run(api, cases).findings]

    right = _example(name="the basket", expect_json={"total": 3.0, "items": [{"name": "tea"}]}, expect_has=["id"])
    assert messages(right) == []
    assert messages(_example(name="the total", expect_json={"total": 2.5})) == [
        'the example "the total": the answer.total must be 2.5, but it is 3.0.'
    ]
    assert messages(_example(name="status", expect_status=404)) == ['the example "status": the status must be 404, but it is 200.']
    assert messages(_example(name="keys", expect_has=["owner"])) == ['the example "keys": the answer has no "owner".']
    assert messages(_example(name="list", expect_json={"items": []})) == [
        'the example "list": the answer.items must be a list with 0 entries.'
    ]
    assert messages(_example(name="add", method="POST", path="/items", json={"name": "tea"}, expect_status=201)) == []
    # An example is also checked against the contract: here the answer breaks it.
    api.route("GET", "/baskets/1", json_body={"id": 1, "items": [], "total": -5})
    assert messages(_example(name="negative", expect_json={"id": 1})) == [
        'the example "negative" answered 200, but the answer does not fit the contract: the answer.total is smaller than 0.'
    ]
    # An example that expects a server error status is not a "server error" finding.
    # But the contract does not name that status, and this is said.
    api.route("GET", "/baskets/1", 503)
    assert messages(_example(name="down for repair", expect_status=503)) == [
        'the example "down for repair" answered with status 503. The contract does not name this status for it.'
    ]


def test_two_examples_with_the_same_problem_give_one_finding_per_example(api: DemoApi) -> None:
    api.route("GET", "/baskets/1", 500)
    cases = [example_case(_example(name=name), Values({}), _contract()) for name in ("first", "second", "first")]
    output = _run(api, cases)
    assert len(output.findings) == 2 and len({finding.fingerprint for finding in output.findings}) == 2


# ---- a login: keep a value of one answer for the next requests ---------------

LOGIN = (
    '[[example]]\nname = "log in"\nmethod = "POST"\npath = "/login"\n'
    'json = { user = "test", password = "${QA_TEST_PASSWORD}" }\nexpect_status = 200\n'
    'save = { SAVED_TOKEN = "data.token" }\n'
    '[[example]]\nname = "my basket"\npath = "/baskets/mine"\n'
    'headers = { Authorization = "Bearer ${SAVED_TOKEN}" }\nexpect_status = 200\n'
)


def _login_api(api: DemoApi, token: str = "tok-9f8e7d6c5b4a") -> None:
    def mine(seen: Seen) -> tuple[int, bytes]:
        if seen.headers.get("Authorization") != f"Bearer {token}":
            return 401, b'{"error": "who are you?"}'
        return 200, json.dumps({"owner": "test", "token_seen": token}).encode()

    api.route("POST", "/login", json_body={"data": {"token": token}})
    api.route("GET", "/baskets/mine", handler=mine, headers={"Content-Type": "application/json"})


def test_a_token_from_a_login_is_used_by_the_requests_after_it(api: DemoApi, tmp_path: Path) -> None:
    _login_api(api)
    examples = _examples(tmp_path, LOGIN)
    assert examples[0].save == {"SAVED_TOKEN": "data.token"}
    values = Values({"QA_TEST_PASSWORD": "pw-for-tests"})
    output = _run(api, examples, values)
    assert output.findings == [] and output.not_tested == [] and output.sent == 2
    assert api.requests[1].headers["Authorization"] == "Bearer tok-9f8e7d6c5b4a"
    assert values.saved == {"SAVED_TOKEN": "tok-9f8e7d6c5b4a"}

    # The token is a secret of the run: when it shows up in evidence, only its name is shown.
    wrong = examples[1].model_copy(update={"expect_json": {"owner": "somebody else"}})
    (finding,) = _run(api, [examples[0], wrong], Values({"QA_TEST_PASSWORD": "pw-for-tests"})).findings
    assert "tok-9f8e" not in f"{finding.message} {finding.snippet}" and "${SAVED_TOKEN}" in (finding.snippet or "")


def test_a_header_of_qa_toml_can_use_the_token_and_is_left_out_before_the_login(api: DemoApi, tmp_path: Path) -> None:
    _login_api(api)
    login = _examples(tmp_path, LOGIN)[0]
    mine = ApiCase(label="GET /baskets/mine", method="GET", template="/baskets/mine", path="/baskets/mine")
    values = Values({"QA_TEST_PASSWORD": "pw-for-tests"})
    output = _run(api, [login, mine], values, headers={"Authorization": "Bearer ${SAVED_TOKEN}"})
    assert output.findings == [] and output.not_tested == []
    assert "Authorization" not in api.requests[0].headers  # the login itself has no token yet
    assert api.requests[1].headers["Authorization"] == "Bearer tok-9f8e7d6c5b4a"


def test_when_the_login_fails_the_requests_that_need_the_token_are_not_sent(api: DemoApi, tmp_path: Path) -> None:
    _login_api(api)
    api.route("POST", "/login", 403, json_body={"error": "wrong password"})
    examples = _examples(tmp_path, LOGIN)
    output = _run(api, examples, Values({"QA_TEST_PASSWORD": "pw-for-tests"}))
    (finding,) = output.findings
    assert finding.message.startswith('the example "log in": the status must be 200, but it is 403.')
    assert [note.reason for note in output.not_tested] == ['The example "my basket" was not sent. The value SAVED_TOKEN is not set.']
    assert all(seen.path == "/login" for seen in api.requests)

    # The login answers 200, but the token is not where the example says: that is a failed example.
    api.route("POST", "/login", json_body={"token": "elsewhere"})
    (finding, *_rest) = _run(api, examples, Values({"QA_TEST_PASSWORD": "pw-for-tests"})).findings
    assert 'the answer has no text or number at "data.token" to keep.' in finding.message

    # Without the test password nothing is sent at all.
    api.requests.clear()
    output = _run(api, examples, Values({}))
    assert api.requests == [] and len(output.not_tested) == 2
    assert output.not_tested[0].reason == 'The example "log in" was not sent. The value QA_TEST_PASSWORD is not set.'


def test_a_kept_value_needs_a_name_that_starts_with_saved(tmp_path: Path) -> None:
    base = '[[example]]\nname = "x"\npath = "/a"\nexpect_status = 200\n'
    for bad in ('save = { TOKEN = "token" }', 'save = { QA_TEST_TOKEN = "token" }', 'save = { SAVED_token = "token" }', 'save = { SAVED_T = "" }'):
        with pytest.raises(ApiTestError, match="A name must look like SAVED_TOKEN"):
            _examples(tmp_path, base + bad + "\n")
    assert _examples(tmp_path, base + 'save = { SAVED_ID_2 = "id" }\n')[0].save == {"SAVED_ID_2": "id"}
    # A kept value can only be used under its own name. The environment cannot be read through it.
    values = Values({"SAVED_HOME": "from-the-environment"})
    with pytest.raises(apitest._Missing):
        values.fill("${SAVED_HOME}")


# ---- when the run cannot go on ----------------------------------------------


def test_a_test_system_that_falls_down_is_one_finding_and_the_rest_is_not_tested(api: DemoApi) -> None:
    cases, _left = contract_cases(_contract(), {})
    client, target = _client(api)

    real_request = client.request
    sent: list[str] = []

    def request(target: Target, method: str, path: str, **more: Any) -> Any:
        sent.append(path)
        if len(sent) > 2:  # after the second request the demo API is "gone"
            return apitest.ApiResponse(status=0, error="refused")
        return real_request(target, method, path, **more)

    client.request = request  # type: ignore[method-assign]
    output = run_cases(client, target, cases, Values({}))
    (finding,) = output.findings
    assert finding.rule_id == "api.crash" and finding.proof_level is ProofLevel.TOOL_REPORTED
    assert finding.message == (
        "After GET /baskets/{id} the test system did not accept connections any more. It was not sent again."
    )
    (note,) = output.not_tested
    assert (note.area, note.reason) == ("api tests", "The test system does not accept connections. 2 request(s) were not sent.")


def test_the_limit_of_the_scope_stops_the_run_and_says_what_was_left(api: DemoApi) -> None:
    cases, _left = contract_cases(_contract(), {})
    client, target = _client(api, max_requests=2)
    output = run_cases(client, target, cases, Values({}))
    assert output.findings == [] and len(api.requests) == 2
    assert [note.reason for note in output.not_tested] == [
        "The limit of 2 requests for one run is reached. 2 request(s) were not sent."
    ]


def test_a_path_that_the_scope_refuses_is_not_sent(api: DemoApi) -> None:
    bad = ApiCase(label="a bad case", method="GET", template="/../admin", path="/../admin")
    good = ApiCase(label="GET /health", method="GET", template="/health", path="/health")
    output = _run(api, [bad, good])
    assert api.paths() == ["GET /health"] and output.findings == []
    assert output.not_tested[0].reason == "a bad case was not sent. A request path must not go up with dots."
