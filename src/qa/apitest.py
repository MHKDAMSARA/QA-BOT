"""API tests: send requests to the test system, check every answer, replay every failure.

PLAN.md, section 7, Phase 3. No model is used here.

Where the requests come from:

* Your examples (``api-examples.toml`` in the commit): input and the
  answer that you expect. This is the only place where the tool knows
  what is RIGHT, because you said so.
* The contract (OpenAPI): every operation that only reads (GET, HEAD,
  OPTIONS) is called once. Operations that change data are not called
  from the contract: add an example for them.

What is checked on every answer, without an expected result from you:

* a server error (status 500 and up), no answer in time, a crash,
* an answer that does not fit the contract (wrong shape),
* a status that the contract does not name,
* an answer that is slower than the limit.

A failure is sent again (3 times by default). Only when it fails every
time it is "reproduced". Otherwise it stays "reported by a tool".

Rules:

* Every request goes through qa.apiclient.ScopeClient: only the scope.
* The examples and the contract come from the commit. They are data.
  They cannot name a host. A value from the environment can only be
  used when its name starts with QA_TEST_, so a commit cannot make the
  tool send one of your real keys to the test system.
* The value of such a name is put in at the last moment. The evidence
  shows the name, for example ${QA_TEST_KEY}, never the value.
"""

from __future__ import annotations

import json
import re
import tomllib
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from qa import jsonshape
from qa.apiclient import METHODS, ApiResponse, ScopeClient
from qa.fingerprint import api_finding_fingerprint
from qa.models import Finding, FindingKind, NotTested, ProofLevel, Severity
from qa.openapi import Contract, Operation, Param
from qa.safe_text import one_line
from qa.scope import LimitReached, ScopeError, Target

TOOL = "api"
AREA = "api tests"
ENV_PREFIX = "QA_TEST_"
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
MAX_EXAMPLES = 500
MAX_EXAMPLES_BYTES = 1024 * 1024
MAX_EVIDENCE_CHARS = 300  # of the answer, in the evidence of a finding
MIN_MASK_CHARS = 3  # a shorter test value is not searched for in an answer

SERVER_ERROR = "server-error"
NO_ANSWER = "no-answer"
CRASH = "crash"
WRONG_SHAPE = "wrong-shape"
UNKNOWN_STATUS = "undocumented-status"
SLOW = "slow"
EXAMPLE = "example"
SEVERITY: dict[str, Severity] = {
    SERVER_ERROR: Severity.HIGH,
    NO_ANSWER: Severity.HIGH,
    CRASH: Severity.HIGH,
    EXAMPLE: Severity.MEDIUM,
    WRONG_SHAPE: Severity.MEDIUM,
    UNKNOWN_STATUS: Severity.LOW,
    SLOW: Severity.LOW,
}

_PLACE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_TEMPLATE_PLACE = re.compile(r"\{([^{}/]+)\}")


class ApiTestError(Exception):
    """The API tests cannot be prepared. The text is one simple sentence."""


class _Missing(Exception):
    """A value from the environment is not set."""


# --------------------------------------------------------------------------
# Your examples
# --------------------------------------------------------------------------


class Example(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str = Field(min_length=1, max_length=120)
    method: str = "GET"
    path: str = Field(min_length=1, max_length=1000)
    query: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    body: Any = Field(default=None, alias="json")  # the JSON body of the request
    expect_status: int = Field(ge=100, le=599)
    expect_json: Any = None  # every key here must be in the answer, with this value
    expect_has: list[str] = Field(default_factory=list)  # keys that the answer must have


class _ExampleFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    example: list[Example] = Field(default_factory=list, max_length=MAX_EXAMPLES)


def load_examples(path: Path) -> list[Example]:
    """Read the examples file of the commit. Raises ApiTestError with one sentence."""
    try:
        if path.stat().st_size > MAX_EXAMPLES_BYTES:
            raise ApiTestError(f"The examples file is too big: {path.name}")
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        raise ApiTestError(f"The examples file is not in the commit: {path.name}") from None
    except OSError:
        raise ApiTestError(f"The examples file cannot be read: {path.name}") from None
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise ApiTestError(f"The examples file {path.name} is not valid TOML.") from None
    try:
        examples = _ExampleFile.model_validate(data).example
    except ValidationError as err:
        first = err.errors(include_input=False, include_url=False, include_context=False)[0]
        key = ".".join(str(part) for part in first["loc"]) or "(the whole file)"
        raise ApiTestError(f"The examples file {path.name} has a problem at {key}: {first['msg']}.") from None
    for example in examples:
        if example.method.upper() not in METHODS:
            raise ApiTestError(f'The example "{one_line(example.name, 80)}" has a method that is not allowed.')
    return examples


# --------------------------------------------------------------------------
# Values from the environment
# --------------------------------------------------------------------------


class Values:
    """Fills ${QA_TEST_...} from the environment, and remembers what was used."""

    def __init__(self, env: Mapping[str, str]) -> None:
        self._env = env
        self.used: dict[str, str] = {}  # name -> value. In memory only.

    def fill(self, text: str, *, for_path: bool = False) -> str:
        def one(match: re.Match[str]) -> str:
            name = match.group(1)
            if not name.startswith(ENV_PREFIX):
                raise ApiTestError(
                    f"Only a value whose name starts with {ENV_PREFIX} can be used in a test, not ${{{name[:40]}}}."
                )
            value = self._env.get(name)
            if not value:
                raise _Missing(name)
            self.used[name] = value
            return urllib.parse.quote(value, safe="") if for_path else value

        return _PLACE.sub(one, text)

    def fill_json(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.fill(value)
        if isinstance(value, list):
            return [self.fill_json(item) for item in value]
        if isinstance(value, dict):
            return {key: self.fill_json(item) for key, item in value.items()}
        return value

    def hide(self, text: str) -> str:
        """Put the name back where a value shows up, for example in an answer."""
        for name, value in sorted(self.used.items(), key=lambda item: -len(item[1])):
            if len(value) >= MIN_MASK_CHARS:
                text = text.replace(value, f"${{{name}}}")
        return text


# --------------------------------------------------------------------------
# One request to send
# --------------------------------------------------------------------------


@dataclass
class ApiCase:
    label: str  # for messages: "GET /baskets/{id}" or 'the example "..."'
    method: str
    template: str  # the path as the contract or the example writes it (no values of the environment)
    path: str  # the path that is sent
    query: list[tuple[str, str]] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes | None = None
    shown: str = ""  # the request for the evidence: with names, not with values
    invented: bool = False  # the tool made up a value, so a "not found" answer says nothing
    example: Example | None = None
    operation: Operation | None = None

    @property
    def where(self) -> str:
        return f"{self.method} {self.template}"


def _made_up(schema: dict[str, Any]) -> str:
    kind = schema.get("type")
    kind = next((item for item in kind if item != "null"), None) if isinstance(kind, list) else kind
    if kind in ("integer", "number"):
        return "1"
    if kind == "boolean":
        return "true"
    form = schema.get("format")
    if form == "uuid":
        return "00000000-0000-4000-8000-000000000000"
    if form == "date":
        return "2026-01-01"
    if form == "date-time":
        return "2026-01-01T00:00:00Z"
    return "test"


def _as_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return value if isinstance(value, str) else json.dumps(value)


def _value(param: Param) -> tuple[str, bool]:
    """(the text to send, True when the tool made it up)."""
    if param.has_example and not isinstance(param.example, (dict, list)) and param.example is not None:
        return _as_text(param.example), False
    return _made_up(param.schema), True


def contract_cases(contract: Contract, headers: Mapping[str, str]) -> tuple[list[ApiCase], int]:
    """One request for every operation that only reads. Also: how many operations were left out."""
    cases: list[ApiCase] = []
    left_out = 0
    for operation in contract.operations:
        if operation.method not in SAFE_METHODS:
            left_out += 1
            continue
        invented = False
        path_values: dict[str, str] = {}
        query: list[tuple[str, str]] = []
        sent_headers = dict(headers)
        for param in operation.params:
            if not param.required:
                continue
            text, made_up = _value(param)
            invented = invented or made_up
            if param.where == "path":
                path_values[param.name] = urllib.parse.quote(text, safe="")
            elif param.where == "query":
                query.append((param.name, text))
            elif param.name.lower() not in {name.lower() for name in sent_headers}:
                sent_headers[param.name] = text
        names = _TEMPLATE_PLACE.findall(operation.path)
        invented = invented or any(name not in path_values for name in names)
        path = _TEMPLATE_PLACE.sub(lambda match: path_values.get(match.group(1), "test"), operation.path)
        shown = f"{operation.method} {path}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
        cases.append(
            ApiCase(
                label=operation.label,
                method=operation.method,
                template=operation.path,
                path=path,
                query=query,
                headers=sent_headers,
                shown=shown,
                invented=invented,
                operation=operation,
            )
        )
    return cases, left_out


def example_case(example: Example, values: Values, headers: Mapping[str, str], contract: Contract | None) -> ApiCase:
    """The request of one example. Raises _Missing when a value of the environment is not set."""
    method = example.method.upper()
    path = values.fill(example.path, for_path=True)
    query = [(key, values.fill(text)) for key, text in example.query.items()]
    sent_headers = {**headers, **{key: values.fill(text) for key, text in example.headers.items()}}
    body: bytes | None = None
    shown = f"{method} {example.path}" + (f"?{urllib.parse.urlencode(example.query)}" if example.query else "")
    if example.body is not None:
        body = json.dumps(values.fill_json(example.body)).encode("utf-8")
        sent_headers.setdefault("Content-Type", "application/json")
        shown += "\nbody: " + one_line(json.dumps(example.body), MAX_EVIDENCE_CHARS)
    operation = None
    if contract is not None:
        plain = path.split("?")[0]
        operation = next((op for op in contract.operations if op.method == method and op.matches(plain)), None)
    return ApiCase(
        label=f'the example "{one_line(example.name, 80)}"',
        method=method,
        template=operation.path if operation is not None else example.path,
        path=path,
        query=query,
        headers=sent_headers,
        body=body,
        shown=shown,
        example=example,
        operation=operation,
    )


# --------------------------------------------------------------------------
# Is an answer a problem?
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Problem:
    check: str
    text: str  # one sentence, with no value of the environment


def _json_of(answer: ApiResponse) -> tuple[Any, bool]:
    """(the parsed JSON, True when the body is JSON)."""
    try:
        return json.loads(answer.body.decode("utf-8")), True
    except (ValueError, UnicodeDecodeError):
        return None, False


def _difference(expected: Any, actual: Any, where: str) -> str | None:
    """The first place where the answer does not hold what the example expects."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return f"{where} must be an object"
        for key, item in expected.items():
            if key not in actual:
                return f'{where} has no "{one_line(str(key), 60)}"'
            found = _difference(item, actual[key], f"{where}.{one_line(str(key), 60)}")
            if found is not None:
                return found
        return None
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return f"{where} must be a list with {len(expected)} entries"
        for index, item in enumerate(expected):
            found = _difference(item, actual[index], f"{where}[{index}]")
            if found is not None:
                return found
        return None
    if not jsonshape.same(expected, actual):
        return f"{where} must be {one_line(json.dumps(expected), 80)}, but it is {one_line(json.dumps(actual), 80)}"
    return None


def _example_problem(case: ApiCase, answer: ApiResponse) -> Problem | None:
    example = case.example
    assert example is not None
    if answer.status != example.expect_status:
        return Problem(EXAMPLE, f"{case.label}: the status must be {example.expect_status}, but it is {answer.status}.")
    if example.expect_json is None and not example.expect_has:
        return None
    data, is_json = _json_of(answer)
    if not is_json:
        return Problem(EXAMPLE, f"{case.label}: the answer must be JSON, but it is not.")
    for key in example.expect_has:
        if not isinstance(data, dict) or key not in data:
            return Problem(EXAMPLE, f'{case.label}: the answer has no "{one_line(key, 60)}".')
    found = None if example.expect_json is None else _difference(example.expect_json, data, "the answer")
    return None if found is None else Problem(EXAMPLE, f"{case.label}: {found}.")


def _contract_problem(case: ApiCase, answer: ApiResponse) -> Problem | None:
    operation = case.operation
    assert operation is not None
    known, schema = operation.documented(answer.status)
    if not known:
        # A value that the tool made up can give "not found". That says nothing about the API.
        if case.invented and 400 <= answer.status < 500:
            return None
        return Problem(
            UNKNOWN_STATUS,
            f"{case.label} answered with status {answer.status}. The contract does not name this status for it.",
        )
    if schema is None or case.method == "HEAD" or not answer.body:
        return None
    data, is_json = _json_of(answer)
    if not is_json:
        text = "it was cut, because it is very long" if answer.cut else "it is not JSON"
        return Problem(WRONG_SHAPE, f"{case.label} answered {answer.status}, but the answer cannot be checked: {text}.")
    found = jsonshape.problem(data, schema, operation.root)
    if found is None:
        return None
    return Problem(
        WRONG_SHAPE, f"{case.label} answered {answer.status}, but the answer does not fit the contract: {one_line(found, 200)}."
    )


def judge(case: ApiCase, answer: ApiResponse, slow_s: float, timeout_s: float) -> Problem | None:
    """The most important problem of one answer, or None."""
    expected = case.example.expect_status if case.example is not None else None
    if answer.status == 0:
        if answer.error == "timeout":
            return Problem(NO_ANSWER, f"{case.label} gave no answer in {timeout_s:g} seconds.")
        return Problem(NO_ANSWER, f"{case.label} gave no answer: the connection failed.")
    if answer.status >= 500 and answer.status != expected:
        return Problem(SERVER_ERROR, f"{case.label} answered with status {answer.status}: a server error.")
    found = _example_problem(case, answer) if case.example is not None else None
    if found is None and case.operation is not None:
        found = _contract_problem(case, answer)
    if found is None and answer.seconds > slow_s:
        found = Problem(SLOW, f"{case.label} took {answer.seconds:.1f} seconds. The limit is {slow_s:g}.")
    return found


# --------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------


@dataclass
class ApiOutput:
    findings: list[Finding] = field(default_factory=list)
    not_tested: list[NotTested] = field(default_factory=list)
    cases: int = 0  # requests that were planned
    sent: int = 0  # cases that got an answer or a "no answer"
    failed: int = 0
    reproduced: int = 0


def _evidence(case: ApiCase, answer: ApiResponse, values: Values) -> str:
    lines = [case.shown]
    if answer.status == 0:
        lines.append(f"no answer ({answer.error}) after {answer.seconds:.2f} s")
    else:
        lines.append(f"answer: status {answer.status} after {answer.seconds:.2f} s")
        body = one_line(values.hide(answer.text), MAX_EVIDENCE_CHARS)
        if body:
            lines.append(body)
    return "\n".join(lines)


def _finding(case: ApiCase, problem: Problem, answer: ApiResponse, values: Values, again: int, sent: int) -> Finding:
    reproduced = sent > 0 and again == sent
    if sent == 0:
        note = " It was not sent again."
    elif reproduced:
        note = f" It failed again in {again} of {sent} replays."
    else:
        note = f" In the replays it failed {again} of {sent} times."
    name = case.example.name if case.example is not None else ""
    return Finding(
        fingerprint=api_finding_fingerprint(problem.check, case.method, case.template, name),
        kind=FindingKind.API,
        tool=TOOL,
        rule_id=f"api.{problem.check}",
        severity=SEVERITY[problem.check],
        path=case.where,
        message=values.hide(problem.text) + note,
        snippet=_evidence(case, answer, values),
        proof_level=ProofLevel.REPRODUCED if reproduced else ProofLevel.TOOL_REPORTED,
    )


def run_cases(
    client: ScopeClient,
    target: Target,
    cases: list[ApiCase],
    values: Values,
    *,
    replay: int = 3,
    slow_s: float = 2.0,
    timeout_s: float = 10.0,
) -> ApiOutput:
    """Send every case, check the answer, and replay each failure. Never raises for a failed case."""
    output = ApiOutput(cases=len(cases))
    seen: set[str] = set()
    answered: list[ApiCase] = []  # the last case that got an answer from the test system

    def send(case: ApiCase) -> ApiResponse:
        answer = client.request(target, case.method, case.path, query=case.query, headers=case.headers, body=case.body)
        if answer.status != 0:
            answered[:] = [case]
        return answer

    def add(finding: Finding) -> None:
        if finding.fingerprint not in seen:  # two examples can hit the same problem
            seen.add(finding.fingerprint)
            output.findings.append(finding)
            output.failed += 1
            output.reproduced += int(finding.proof_level is ProofLevel.REPRODUCED)

    def stop(reason: str, done: int) -> None:
        left = len(cases) - done
        output.not_tested.append(NotTested(area=AREA, reason=f"{reason} {left} request(s) were not sent."))

    for position, case in enumerate(cases):
        before = answered[0] if answered else None
        try:
            answer = send(case)
        except LimitReached as err:
            stop(str(err), position)
            break
        except ScopeError as err:
            output.not_tested.append(NotTested(area=AREA, reason=f"{case.label} was not sent. {err}"))
            continue
        output.sent += 1
        if answer.error == "refused":
            # The test system is gone. If it answered before, the last request it answered made it fall.
            if before is not None:
                problem = Problem(CRASH, f"After {before.label} the test system did not accept connections any more.")
                add(_finding(before, problem, answer, values, 0, 0))
            stop("The test system does not accept connections.", position)
            break
        problem = judge(case, answer, slow_s, timeout_s)
        if problem is None:
            continue
        again = replays = 0
        try:
            for _ in range(max(0, replay)):
                later = send(case)
                replays += 1
                found = judge(case, later, slow_s, timeout_s)
                again += int(found is not None and found.check == problem.check)
        except ScopeError as err:
            output.not_tested.append(NotTested(area=AREA, reason=f"{case.label} could not be sent again. {err}"))
        add(_finding(case, problem, answer, values, again, replays))
    return output
