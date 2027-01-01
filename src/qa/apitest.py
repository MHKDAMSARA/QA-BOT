from __future__ import annotations

import json
import re
import tomllib
import urllib.parse
from collections.abc import Collection, Mapping, Sequence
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
from qa.textfiles import load_toml

TOOL = 'api'
AREA = 'api tests'
ENV_PREFIX = 'QA_TEST_'
SAVED_PREFIX = 'SAVED_'
SAFE_METHODS = ('GET', 'HEAD', 'OPTIONS')
MAX_EXAMPLES = 500
MAX_EXAMPLES_BYTES = 1024 * 1024
MAX_EVIDENCE_CHARS = 300
MIN_MASK_CHARS = 3

SERVER_ERROR = 'server-error'
NO_ANSWER = 'no-answer'
CRASH = 'crash'
WRONG_SHAPE = 'wrong-shape'
UNKNOWN_STATUS = 'undocumented-status'
SLOW = 'slow'
EXAMPLE = 'example'
SEVERITY: dict[str, Severity] = {
    SERVER_ERROR: Severity.HIGH,
    NO_ANSWER: Severity.HIGH,
    CRASH: Severity.HIGH,
    EXAMPLE: Severity.MEDIUM,
    WRONG_SHAPE: Severity.MEDIUM,
    UNKNOWN_STATUS: Severity.LOW,
    SLOW: Severity.LOW,
}
_SOFT_CHECKS = (WRONG_SHAPE, UNKNOWN_STATUS, SLOW)

_PLACE = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}')
_TEMPLATE_PLACE = re.compile(r'\{([^{}/]+)\}')
_SAVED_NAME = re.compile(r'SAVED_[A-Z0-9_]{1,60}')


class ApiTestError(Exception):
    pass


class _Missing(Exception):
    pass


class Example(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True)

    name: str = Field(min_length=1, max_length=120)
    method: str = 'GET'
    path: str = Field(min_length=1, max_length=1000)
    query: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    body: Any = Field(default=None, alias='json')
    expect_status: int = Field(ge=100, le=599)
    expect_json: Any = None
    expect_has: list[str] = Field(default_factory=list)
    save: dict[str, str] = Field(default_factory=dict)


class _ExampleFile(BaseModel):
    model_config = ConfigDict(extra='forbid')

    example: list[Example] = Field(default_factory=list, max_length=MAX_EXAMPLES)


def load_examples(path: Path) -> list[Example]:
    """Read the examples file of the commit. Raises ApiTestError with one sentence."""
    try:
        if path.stat().st_size > MAX_EXAMPLES_BYTES:
            raise ApiTestError(f'The examples file is too big: {path.name}')
        data = load_toml(path)
    except FileNotFoundError:
        raise ApiTestError(f'The examples file is not in the commit: {path.name}') from None
    except OSError:
        raise ApiTestError(f'The examples file cannot be read: {path.name}') from None
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise ApiTestError(f'The examples file {path.name} is not valid TOML.') from None
    try:
        examples = _ExampleFile.model_validate(data).example
    except ValidationError as err:
        first = err.errors(include_input=False, include_url=False, include_context=False)[0]
        key = '.'.join(str(part) for part in first['loc']) or '(the whole file)'
        raise ApiTestError(f'The examples file {path.name} has a problem at {key}: {first["msg"]}.') from None
    for example in examples:
        name = one_line(example.name, 80)
        if example.method.upper() not in METHODS:
            raise ApiTestError(f'The example "{name}" has a method that is not allowed.')
        for saved, key in example.save.items():
            if _SAVED_NAME.fullmatch(saved) is None or not key.strip():
                raise ApiTestError(
                    f'The example "{name}" keeps a value under a name that is not allowed. '
                    f'A name must look like {SAVED_PREFIX}TOKEN.'
                )
    return examples


class Values:
    def __init__(self, env: Mapping[str, str]) -> None:
        self._env = env
        self.saved: dict[str, str] = {}
        self.used: dict[str, str] = {}

    def _find(self, name: str) -> str | None:
        if name.startswith(ENV_PREFIX):
            return self._env.get(name) or None
        if name.startswith(SAVED_PREFIX):
            return self.saved.get(name)
        raise ApiTestError(
            f'Only a value whose name starts with {ENV_PREFIX} or {SAVED_PREFIX} can be used in a test, '
            f'not ${{{name[:40]}}}.'
        )

    def check(self, text: str) -> list[str]:
        names = _PLACE.findall(text)
        for name in names:
            self._find(name)
        return names

    def fill(self, text: str, *, for_path: bool = False) -> str:
        def one(match: re.Match[str]) -> str:
            name = match.group(1)
            value = self._find(name)
            if value is None:
                raise _Missing(name)
            self.used[name] = value
            return urllib.parse.quote(value, safe='') if for_path else value

        return _PLACE.sub(one, text)

    def keep(self, name: str, value: str) -> None:
        self.saved[name] = value
        self.used[name] = value

    def fill_json(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.fill(value)
        if isinstance(value, list):
            return [self.fill_json(item) for item in value]
        if isinstance(value, dict):
            return {key: self.fill_json(item) for key, item in value.items()}
        return value

    def hide(self, text: str) -> str:
        for name, value in sorted(self.used.items(), key=lambda item: -len(item[1])):
            if len(value) >= MIN_MASK_CHARS:
                text = text.replace(value, f'${{{name}}}')
        return text


@dataclass
class ApiCase:
    label: str
    method: str
    template: str
    path: str
    query: list[tuple[str, str]] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes | None = None
    shown: str = ''
    invented: bool = False
    example: Example | None = None
    operation: Operation | None = None

    @property
    def where(self) -> str:
        return f'{self.method} {self.template}'


def _made_up(schema: dict[str, Any]) -> str:
    kind = schema.get('type')
    kind = next((item for item in kind if item != 'null'), None) if isinstance(kind, list) else kind
    if kind in ('integer', 'number'):
        return '1'
    if kind == 'boolean':
        return 'true'
    form = schema.get('format')
    if form == 'uuid':
        return '00000000-0000-4000-8000-000000000000'
    if form == 'date':
        return '2026-01-01'
    if form == 'date-time':
        return '2026-01-01T00:00:00Z'
    return 'test'


def _as_text(value: Any) -> str:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return value if isinstance(value, str) else json.dumps(value)


def _value(param: Param) -> tuple[str, bool]:
    if param.has_example and not isinstance(param.example, (dict, list)) and param.example is not None:
        return _as_text(param.example), False
    return _made_up(param.schema), True


def contract_cases(contract: Contract, common_headers: Collection[str] = ()) -> tuple[list[ApiCase], int]:
    cases: list[ApiCase] = []
    left_out = 0
    common = {name.lower() for name in common_headers}
    for operation in contract.operations:
        if operation.method not in SAFE_METHODS:
            left_out += 1
            continue
        invented = False
        path_values: dict[str, str] = {}
        query: list[tuple[str, str]] = []
        sent_headers: dict[str, str] = {}
        for param in operation.params:
            if not param.required:
                continue
            text, made_up = _value(param)
            if param.where == 'path':
                path_values[param.name] = urllib.parse.quote(text, safe='')
            elif param.where == 'query':
                query.append((param.name, text))
            elif param.name.lower() in common:
                continue
            else:
                sent_headers[param.name] = text
            invented = invented or made_up
        names = _TEMPLATE_PLACE.findall(operation.path)
        invented = invented or any(name not in path_values for name in names)
        path = _TEMPLATE_PLACE.sub(lambda match: path_values.get(match.group(1), 'test'), operation.path)
        shown = f'{operation.method} {path}' + (f'?{urllib.parse.urlencode(query)}' if query else '')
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


def example_case(example: Example, values: Values, contract: Contract | None = None) -> ApiCase:
    method = example.method.upper()
    path = values.fill(example.path, for_path=True)
    query = [(key, values.fill(text)) for key, text in example.query.items()]
    sent_headers = {key: values.fill(text) for key, text in example.headers.items()}
    body: bytes | None = None
    shown = f'{method} {example.path}' + (
        f'?{urllib.parse.urlencode(example.query)}' if example.query else ''
    )
    if example.body is not None:
        body = json.dumps(values.fill_json(example.body)).encode('utf-8')
        sent_headers.setdefault('Content-Type', 'application/json')
        shown += '\nbody: ' + one_line(json.dumps(example.body), MAX_EVIDENCE_CHARS)
    operation = None
    if contract is not None:
        plain = path.split('?')[0]
        operation = next(
            (op for op in contract.operations if op.method == method and op.matches(plain)), None
        )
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


@dataclass(frozen=True)
class Problem:
    check: str
    text: str


def _json_of(answer: ApiResponse) -> tuple[Any, bool]:
    try:
        return json.loads(answer.body.decode('utf-8')), True
    except (ValueError, UnicodeDecodeError):
        return None, False


def _difference(expected: Any, actual: Any, where: str) -> str | None:
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return f'{where} must be an object'
        for key, item in expected.items():
            if key not in actual:
                return f'{where} has no "{one_line(str(key), 60)}"'
            found = _difference(item, actual[key], f'{where}.{one_line(str(key), 60)}')
            if found is not None:
                return found
        return None
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return f'{where} must be a list with {len(expected)} entries'
        for index, item in enumerate(expected):
            found = _difference(item, actual[index], f'{where}[{index}]')
            if found is not None:
                return found
        return None
    if not jsonshape.same(expected, actual):
        return f'{where} must be {one_line(json.dumps(expected), 80)}, but it is {one_line(json.dumps(actual), 80)}'
    return None


def _example_problem(case: ApiCase, answer: ApiResponse) -> Problem | None:
    example = case.example
    assert example is not None
    if answer.status != example.expect_status:
        return Problem(
            EXAMPLE, f'{case.label}: the status must be {example.expect_status}, but it is {answer.status}.'
        )
    if example.expect_json is None and not example.expect_has and not example.save:
        return None
    data, is_json = _json_of(answer)
    if not is_json:
        return Problem(EXAMPLE, f'{case.label}: the answer must be JSON, but it is not.')
    for key in example.expect_has:
        if not isinstance(data, dict) or key not in data:
            return Problem(EXAMPLE, f'{case.label}: the answer has no "{one_line(key, 60)}".')
    for key in example.save.values():
        if _kept(data, key) is None:
            return Problem(
                EXAMPLE, f'{case.label}: the answer has no text or number at "{one_line(key, 60)}" to keep.'
            )
    found = None if example.expect_json is None else _difference(example.expect_json, data, 'the answer')
    return None if found is None else Problem(EXAMPLE, f'{case.label}: {found}.')


def _kept(data: Any, key: str) -> str | None:
    node = data
    for part in key.strip().split('.'):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    if isinstance(node, bool) or not isinstance(node, (str, int, float)) or node == '':
        return None
    return str(node)


def _contract_problem(case: ApiCase, answer: ApiResponse) -> Problem | None:
    operation = case.operation
    assert operation is not None
    known, schema = operation.documented(answer.status)
    if not known:
        if case.invented and 400 <= answer.status < 500:
            return None
        return Problem(
            UNKNOWN_STATUS,
            f'{case.label} answered with status {answer.status}. The contract does not name this status for it.',
        )
    if schema is None or case.method == 'HEAD' or not answer.body:
        return None
    data, is_json = _json_of(answer)
    if not is_json:
        text = 'it was cut, because it is very long' if answer.cut else 'it is not JSON'
        return Problem(
            WRONG_SHAPE, f'{case.label} answered {answer.status}, but the answer cannot be checked: {text}.'
        )
    found = jsonshape.problem(data, schema, operation.root)
    if found is None:
        return None
    return Problem(
        WRONG_SHAPE,
        f'{case.label} answered {answer.status}, but the answer does not fit the contract: {one_line(found, 200)}.',
    )


def judge(case: ApiCase, answer: ApiResponse, slow_s: float, timeout_s: float) -> Problem | None:
    expected = case.example.expect_status if case.example is not None else None
    if answer.status == 0:
        if answer.error == 'timeout':
            return Problem(NO_ANSWER, f'{case.label} gave no answer in {timeout_s:g} seconds.')
        return Problem(NO_ANSWER, f'{case.label} gave no answer: the connection failed.')
    if answer.status >= 500 and answer.status != expected:
        return Problem(SERVER_ERROR, f'{case.label} answered with status {answer.status}: a server error.')
    found = _example_problem(case, answer) if case.example is not None else None
    if found is None and case.operation is not None:
        found = _contract_problem(case, answer)
    if found is None and answer.seconds > slow_s:
        found = Problem(SLOW, f'{case.label} took {answer.seconds:.1f} seconds. The limit is {slow_s:g}.')
    return found


@dataclass
class ApiOutput:
    findings: list[Finding] = field(default_factory=list)
    not_tested: list[NotTested] = field(default_factory=list)
    cases: int = 0
    sent: int = 0
    failed: int = 0
    reproduced: int = 0


def _evidence(case: ApiCase, answer: ApiResponse, values: Values) -> str:
    lines = [case.shown]
    if answer.status == 0:
        lines.append(f'no answer ({answer.error}) after {answer.seconds:.2f} s')
    else:
        lines.append(f'answer: status {answer.status} after {answer.seconds:.2f} s')
        body = one_line(values.hide(answer.text), MAX_EVIDENCE_CHARS)
        if body:
            lines.append(body)
    return '\n'.join(lines)


def _finding(
    case: ApiCase, problem: Problem, answer: ApiResponse, values: Values, again: int, sent: int
) -> Finding:
    reproduced = sent > 0 and again == sent
    if sent == 0:
        note = ' It was not sent again.'
    elif reproduced:
        note = f' It failed again in {again} of {sent} replays.'
    else:
        note = f' In the replays it failed {again} of {sent} times.'
    name = case.example.name if case.example is not None else ''
    return Finding(
        fingerprint=api_finding_fingerprint(problem.check, case.method, case.template, name),
        kind=FindingKind.API,
        tool=TOOL,
        rule_id=f'api.{problem.check}',
        severity=SEVERITY[problem.check],
        path=case.where,
        message=values.hide(problem.text) + note,
        snippet=_evidence(case, answer, values),
        proof_level=ProofLevel.REPRODUCED if reproduced else ProofLevel.TOOL_REPORTED,
    )


def _common_headers(values: Values, templates: Mapping[str, str]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name, text in templates.items():
        try:
            headers[name] = values.fill(text)
        except _Missing as missing:
            if not str(missing).startswith(SAVED_PREFIX):
                raise
    return headers


def run_cases(
    client: ScopeClient,
    target: Target,
    items: Sequence[ApiCase | Example],
    values: Values,
    *,
    headers: Mapping[str, str] | None = None,
    contract: Contract | None = None,
    replay: int = 3,
    slow_s: float = 2.0,
    timeout_s: float = 10.0,
) -> ApiOutput:
    output = ApiOutput(cases=len(items))
    seen: set[str] = set()
    answered: list[ApiCase] = []
    templates = dict(headers or {})

    def send(case: ApiCase, common: Mapping[str, str]) -> ApiResponse:
        answer = client.request(
            target,
            case.method,
            case.path,
            query=case.query,
            headers={**common, **case.headers},
            body=case.body,
        )
        if answer.status != 0:
            answered[:] = [case]
        return answer

    def add(finding: Finding) -> None:
        if finding.fingerprint not in seen:
            seen.add(finding.fingerprint)
            output.findings.append(finding)
            output.failed += 1
            output.reproduced += int(finding.proof_level is ProofLevel.REPRODUCED)

    def skip(label: str, reason: str) -> None:
        output.not_tested.append(NotTested(area=AREA, reason=f'{label} was not sent. {reason}'))

    def stop(reason: str, done: int) -> None:
        left = len(items) - done
        output.not_tested.append(NotTested(area=AREA, reason=f'{reason} {left} request(s) were not sent.'))

    for position, item in enumerate(items):
        label = f'The example "{one_line(item.name, 80)}"' if isinstance(item, Example) else item.label
        try:
            case = example_case(item, values, contract) if isinstance(item, Example) else item
            common = _common_headers(values, templates)
        except _Missing as missing:
            skip(label, f'The value {missing} is not set.')
            continue
        except ApiTestError as err:
            skip(label, str(err))
            continue
        before = answered[0] if answered else None
        try:
            answer = send(case, common)
        except LimitReached as err:
            stop(str(err), position)
            break
        except ScopeError as err:
            skip(label, str(err))
            continue
        output.sent += 1
        if answer.error == 'refused':
            if before is not None:
                problem = Problem(
                    CRASH, f'After {before.label} the test system did not accept connections any more.'
                )
                add(_finding(before, problem, answer, values, 0, 0))
            stop('The test system does not accept connections.', position)
            break
        problem = judge(case, answer, slow_s, timeout_s)
        if isinstance(item, Example) and item.save and (problem is None or problem.check in _SOFT_CHECKS):
            data, _is_json = _json_of(answer)
            for name, key in item.save.items():
                kept = _kept(data, key)
                if kept is not None:
                    values.keep(name, kept)
        if problem is None:
            continue
        again = replays = 0
        try:
            for _ in range(max(0, replay)):
                later = send(case, common)
                replays += 1
                found = judge(case, later, slow_s, timeout_s)
                again += int(found is not None and found.check == problem.check)
        except ScopeError as err:
            output.not_tested.append(
                NotTested(area=AREA, reason=f'{case.label} could not be sent again. {err}')
            )
        add(_finding(case, problem, answer, values, again, replays))
    return output
