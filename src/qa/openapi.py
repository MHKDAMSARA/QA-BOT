from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from qa.jsonshape import follow
from qa.textfiles import read_text

MAX_CONTRACT_BYTES = 5 * 1024 * 1024
MAX_OPERATIONS = 2000
_METHODS = ('get', 'put', 'post', 'delete', 'options', 'head', 'patch')
_PLACE = re.compile(r'\{([^{}/]+)\}')


class ContractError(Exception):
    pass


@dataclass(frozen=True)
class Param:
    name: str
    where: str
    required: bool
    schema: dict[str, Any]
    example: Any = None
    has_example: bool = False


@dataclass(frozen=True)
class Operation:
    method: str
    path: str
    params: tuple[Param, ...] = ()
    has_body: bool = False
    responses: dict[str, Any] = field(default_factory=dict)
    root: Any = None

    @property
    def label(self) -> str:
        return f'{self.method} {self.path}'

    def documented(self, status: int) -> tuple[bool, Any]:
        for key in (str(status), f'{status // 100}XX', f'{status // 100}xx', 'default'):
            if key in self.responses:
                return True, self.responses[key]
        return False, None

    def matches(self, path: str) -> bool:
        pattern = ''.join(
            '[^/]+' if index % 2 else re.escape(part) for index, part in enumerate(_PLACE.split(self.path))
        )
        return re.fullmatch(pattern, path) is not None


@dataclass(frozen=True)
class Contract:
    title: str
    operations: tuple[Operation, ...]
    notes: tuple[str, ...] = ()


def _resolved(node: Any, root: Any) -> Any:
    if isinstance(node, dict) and '$ref' in node:
        return follow(node['$ref'], root)
    return node


def _example_of(item: dict[str, Any], schema: dict[str, Any]) -> tuple[Any, bool]:
    if 'example' in item:
        return item['example'], True
    examples = item.get('examples')
    if isinstance(examples, dict):
        for entry in examples.values():
            if isinstance(entry, dict) and 'value' in entry:
                return entry['value'], True
    for key in ('example', 'default'):
        if key in schema:
            return schema[key], True
    options = schema.get('enum')
    if isinstance(options, list) and options:
        return options[0], True
    return None, False


def _params(items: Any, root: Any) -> dict[tuple[str, str], Param]:
    found: dict[tuple[str, str], Param] = {}
    for raw in items if isinstance(items, list) else []:
        item = _resolved(raw, root)
        if not isinstance(item, dict):
            continue
        name, where = item.get('name'), item.get('in')
        if not isinstance(name, str) or where not in ('path', 'query', 'header'):
            continue
        schema = _resolved(item.get('schema'), root)
        schema = schema if isinstance(schema, dict) else {}
        example, has_example = _example_of(item, schema)
        required = item.get('required') is True or where == 'path'
        found[(name, where)] = Param(name, where, required, schema, example, has_example)
    return found


def _json_schema(content: Any) -> Any:
    if not isinstance(content, dict):
        return None
    for kind, item in content.items():
        base = str(kind).split(';')[0].strip().lower()
        if (base == 'application/json' or base.endswith('+json')) and isinstance(item, dict):
            return item.get('schema')
    return None


def _responses(raw: Any, root: Any) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for status, item in raw.items() if isinstance(raw, dict) else []:
        answer = _resolved(item, root)
        found[str(status)] = _json_schema(answer.get('content')) if isinstance(answer, dict) else None
    return found


def read_contract(document: Any) -> Contract:
    if not isinstance(document, dict):
        raise ContractError('The contract is not a JSON object.')
    if 'swagger' in document:
        raise ContractError('The contract is OpenAPI 2 (Swagger). This tool reads OpenAPI 3.')
    if not str(document.get('openapi', '')).startswith('3.'):
        raise ContractError('The contract has no line "openapi": "3...". This tool reads OpenAPI 3.')
    paths = document.get('paths')
    if not isinstance(paths, dict):
        raise ContractError('The contract has no "paths".')
    operations: list[Operation] = []
    notes: list[str] = []
    for path, raw_item in paths.items():
        item = _resolved(raw_item, document)
        if not isinstance(path, str) or not path.startswith('/') or not isinstance(item, dict):
            notes.append('A path of the contract could not be read.')
            continue
        shared = _params(item.get('parameters'), document)
        for method in _METHODS:
            raw = item.get(method)
            if not isinstance(raw, dict):
                continue
            params = {**shared, **_params(raw.get('parameters'), document)}
            body = _resolved(raw.get('requestBody'), document)
            operations.append(
                Operation(
                    method=method.upper(),
                    path=path,
                    params=tuple(params.values()),
                    has_body=isinstance(body, dict),
                    responses=_responses(raw.get('responses'), document),
                    root=document,
                )
            )
    if len(operations) > MAX_OPERATIONS:
        raise ContractError(f'The contract has more than {MAX_OPERATIONS} operations.')
    info = document.get('info') if isinstance(document.get('info'), dict) else {}
    return Contract(
        title=str(info.get('title', '')), operations=tuple(operations), notes=tuple(dict.fromkeys(notes))
    )


def load_contract(path: Path) -> Contract:
    try:
        if path.stat().st_size > MAX_CONTRACT_BYTES:
            raise ContractError(f'The contract file is too big: {path}')
        text = read_text(path)
    except FileNotFoundError:
        raise ContractError(f'The contract file is not in the commit: {path.name}') from None
    except (OSError, UnicodeDecodeError):
        raise ContractError(f'The contract file cannot be read: {path.name}') from None
    try:
        document = json.loads(text)
    except ValueError:
        raise ContractError(
            f'The contract file {path.name} is not JSON. A YAML contract must be changed to JSON first.'
        ) from None
    return read_contract(document)
