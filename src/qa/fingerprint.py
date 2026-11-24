"""Stable IDs for findings, so the same finding is not reported twice.

A fingerprint must stay the same when unrelated lines are added above the
finding. So it never contains a line number.

A fingerprint of a secret never contains the secret, not even hashed: a
plain hash of a short password can be guessed offline.
"""

from __future__ import annotations

import hashlib
import re

_WS = re.compile(r"\s+")


def _norm_path(path: str) -> str:
    """Forward slashes, no leading "./" or "/"."""
    p = path.replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _norm_text(text: str) -> str:
    """Collapse all whitespace, so re-indenting does not change the ID."""
    return _WS.sub(" ", text).strip()


def _digest(*parts: str) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode("utf-8", "replace"))
        h.update(b"\x1f")  # separator, so ("ab","c") differs from ("a","bc")
    return h.hexdigest()[:32]


def code_finding_fingerprint(tool: str, rule_id: str, path: str, context: str, occurrence: int = 0) -> str:
    """ID for a SAST or dependency finding.

    ``context`` is the text the finding is about: the flagged source line
    for SAST, or "package@version" for a dependency finding.
    ``occurrence`` separates two identical lines in the same file (0 = first).
    """
    return _digest("code", tool, rule_id, _norm_path(path), _norm_text(context), str(occurrence))


def secret_finding_fingerprint(tool: str, rule_id: str, path: str, occurrence: int) -> str:
    """ID for a secret finding. Uses NO part of the secret.

    ``occurrence`` is the position of this finding among the findings of
    the same rule in the same file, in file order (0 = first).
    """
    return _digest("secret", tool, rule_id, _norm_path(path), str(occurrence))


def test_failure_fingerprint(test_id: str, exception_type: str, top_frame: str) -> str:
    """ID for a failing test: which test, which kind of error, where."""
    return _digest("test", test_id.strip(), exception_type.strip(), _norm_path(top_frame))


def flaky_test_fingerprint(test_id: str) -> str:
    return _digest("flaky", test_id.strip())


def mutant_fingerprint(path: str, function: str, operator: str, before: str, after: str, occurrence: int) -> str:
    """ID for a gap in the tests: which change, in which function of which file.

    ``occurrence`` separates two equal changes in the same function
    (0 = first). No line number: the ID stays the same when lines are
    added above.
    """
    return _digest("mutant", _norm_path(path), function.strip(), operator, before, after, str(occurrence))


def api_finding_fingerprint(check: str, method: str, path: str, example: str = "") -> str:
    """ID for a finding of the API tests: which check, which operation, which example.

    ``path`` is the path as the contract writes it ("/baskets/{id}"), with
    no real value in it. The answer and the time are not part of the ID.
    """
    return _digest("api", check.strip(), method.strip().upper(), path.strip(), example.strip())
