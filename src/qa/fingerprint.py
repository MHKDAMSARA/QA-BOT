from __future__ import annotations

import hashlib
import re

_WS = re.compile(r'\s+')


def _norm_path(path: str) -> str:
    p = path.replace('\\', '/').strip()
    while p.startswith('./'):
        p = p[2:]
    return p.lstrip('/')


def _norm_text(text: str) -> str:
    return _WS.sub(' ', text).strip()


def _digest(*parts: str) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode('utf-8', 'replace'))
        h.update(b'\x1f')
    return h.hexdigest()[:32]


def code_finding_fingerprint(tool: str, rule_id: str, path: str, context: str, occurrence: int = 0) -> str:
    return _digest('code', tool, rule_id, _norm_path(path), _norm_text(context), str(occurrence))


def secret_finding_fingerprint(tool: str, rule_id: str, path: str, occurrence: int) -> str:
    return _digest('secret', tool, rule_id, _norm_path(path), str(occurrence))


def test_failure_fingerprint(test_id: str, exception_type: str, top_frame: str) -> str:
    return _digest('test', test_id.strip(), exception_type.strip(), _norm_path(top_frame))


def flaky_test_fingerprint(test_id: str) -> str:
    return _digest('flaky', test_id.strip())


def mutant_fingerprint(
    path: str, function: str, operator: str, before: str, after: str, occurrence: int
) -> str:
    return _digest('mutant', _norm_path(path), function.strip(), operator, before, after, str(occurrence))


def api_finding_fingerprint(check: str, method: str, path: str, example: str = '') -> str:
    return _digest('api', check.strip(), method.strip().upper(), path.strip(), example.strip())
