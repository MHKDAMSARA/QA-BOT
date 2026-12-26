"""Import a SARIF 2.1.0 file written by a scanner.

Works with the SARIF of Opengrep/Semgrep, osv-scanner, gitleaks and
Betterleaks. Everything in the file is untrusted data: every value is
type-checked before use, and a path never points outside the project.

Secret rule: a finding of kind SECRET has ``snippet=None``. The secret
text goes only into ``ParsedSarif.secret_strings`` (memory only).
"""

from __future__ import annotations

import json
import posixpath
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from qa.fingerprint import code_finding_fingerprint, secret_finding_fingerprint
from qa.models import Finding, FindingKind, Severity
from qa.redact import SecretMask

MAX_SARIF_BYTES = 50 * 1024 * 1024
MAX_SOURCE_BYTES = 5 * 1024 * 1024  # bigger project files are not read
MAX_TEXT = 500

# gitleaks writes this word in place of the secret when it runs with --redact.
_REDACTED_WORDS = {"REDACTED"}

# osv-scanner message: "Package 'regex@1.5.1' is vulnerable to ..."
_PACKAGE_RE = re.compile(r"Package '([^'\s]+@[^'\s]+)'")

_LEVELS: dict[str, Severity] = {
    "error": Severity.HIGH,
    "warning": Severity.MEDIUM,
    "note": Severity.LOW,
    "none": Severity.INFO,
}


@dataclass
class ParsedSarif:
    findings: list[Finding] = field(default_factory=list)
    # Secret text. NEVER stored, logged or printed.
    secret_strings: list[str] = field(default_factory=list, repr=False)


@dataclass
class _Item:
    """One SARIF result, reduced to the values we use."""

    rule_id: str
    severity: Severity
    path: str
    line: int | None
    column: int | None
    end_line: int | None
    end_column: int | None
    message: str
    snippet: str


# --------------------------------------------------------------------------
# Small helpers for untrusted JSON
# --------------------------------------------------------------------------


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _pos_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------


def _load(path: Path) -> dict[str, Any]:
    try:
        size = path.stat().st_size
    except OSError:
        raise ValueError("The SARIF file cannot be read.") from None
    if size > MAX_SARIF_BYTES:
        raise ValueError("The SARIF file is too big (limit: 50 MB).")
    try:
        doc = json.loads(path.read_bytes().decode("utf-8", "replace"))
    except OSError:
        raise ValueError("The SARIF file cannot be read.") from None
    except (ValueError, RecursionError):
        raise ValueError("The SARIF file is not valid JSON.") from None
    if not isinstance(doc, dict) or not isinstance(doc.get("runs"), list):
        raise ValueError("The file is not a SARIF report (no 'runs' list).")
    return doc


# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------


# A Windows path with a drive letter, after "\" was turned into "/": "C:/work".
_DRIVE_RE = re.compile(r"[A-Za-z]:(/|$)")


def _uri_to_path(uri: str) -> str:
    """Turn a URI or a path into a path with forward slashes."""
    text = uri.strip()
    if "://" in text or text.lower().startswith("file:"):
        parts = urlsplit(text)
        text = parts.path
        # "file://C:/work/x.py" (two slashes): the drive was read as a host name.
        if _DRIVE_RE.match(parts.netloc.replace("\\", "/")):
            text = parts.netloc + text
    text = unquote(text).replace("\\", "/")
    # "file:///C:/work/x.py" (the correct form) gives "/C:/work/x.py".
    if text.startswith("/") and _DRIVE_RE.match(text[1:]):
        text = text[1:]
    return text


def _is_absolute(path: str) -> bool:
    return path.startswith("/") or _DRIVE_RE.match(path) is not None


def _project_roots(project_dir: Path) -> list[str]:
    roots = [project_dir.absolute().as_posix()]
    try:
        resolved = project_dir.resolve().as_posix()
    except OSError:
        resolved = roots[0]
    if resolved not in roots:
        roots.append(resolved)
    return [posixpath.normpath(r) for r in roots]


def _inside(path: str, root: str) -> str | None:
    """The part of ``path`` below the folder ``root``, or None if it is not below it."""
    base = root.rstrip("/")
    # Windows does not tell "C:/Work" from "c:/work".
    same_case = (path.lower(), base.lower()) if _DRIVE_RE.match(path) else (path, base)
    if same_case[0] == same_case[1]:
        return ""
    if same_case[0].startswith(same_case[1] + "/"):
        return path[len(base) + 1 :]
    return None


def normalise_path(uri: str, project_dir: Path, base_uri: str = "") -> str:
    """Path of a finding, relative to the project, with forward slashes.

    A path outside the project keeps its normalised absolute form. A
    relative path never climbs out of the project: ".." parts are dropped.
    """
    path = _uri_to_path(uri)
    if base_uri and not _is_absolute(path):
        path = posixpath.join(_uri_to_path(base_uri), path)
    if not path:
        return ""
    if _is_absolute(path):
        norm = posixpath.normpath(path)
        if path.startswith("/"):
            norm = "/" + norm.lstrip("/")
        for root in _project_roots(project_dir):
            below = _inside(norm, root)
            if below is not None:
                return below
        return norm
    parts = [p for p in posixpath.normpath(path).split("/") if p not in ("", ".", "..")]
    return "/".join(parts)


class _SourceFiles:
    """Reads lines of project files. Never reads outside the project."""

    def __init__(self, project_dir: Path) -> None:
        self._root = project_dir.resolve()
        self._cache: dict[str, list[str]] = {}

    def _read(self, rel_path: str) -> list[str]:
        if not rel_path or _is_absolute(rel_path):
            return []
        try:
            target = (self._root / rel_path).resolve()
            # resolve() follows symlinks, so a link that points outside is refused here.
            if not target.is_relative_to(self._root) or not target.is_file():
                return []
            if target.stat().st_size > MAX_SOURCE_BYTES:
                return []
            return target.read_text(encoding="utf-8", errors="replace").splitlines()
        except (OSError, ValueError):
            return []

    def line(self, rel_path: str, number: int | None) -> str:
        """Text of line ``number`` (1 = first). Empty when it cannot be read."""
        if number is None:
            return ""
        if rel_path not in self._cache:
            self._cache[rel_path] = self._read(rel_path)
        lines = self._cache[rel_path]
        return lines[number - 1] if number <= len(lines) else ""


# --------------------------------------------------------------------------
# From SARIF results to items
# --------------------------------------------------------------------------


def _severity_from_score(value: Any) -> Severity | None:
    """CVSS number from the "security-severity" property."""
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    if score >= 9:
        return Severity.CRITICAL
    if score >= 7:
        return Severity.HIGH
    if score >= 4:
        return Severity.MEDIUM
    if score > 0:
        return Severity.LOW
    return None  # 0 or not a number: use the level


def _severity(result: dict[str, Any], rule: dict[str, Any]) -> Severity:
    for holder in (result, rule):
        props = _dict(holder.get("properties"))
        if "security-severity" in props:
            found = _severity_from_score(props["security-severity"])
            if found is not None:
                return found
    level = _str(result.get("level")) or _str(_dict(rule.get("defaultConfiguration")).get("level"))
    return _LEVELS.get(level.lower(), Severity.UNKNOWN)


def _rules_by_id(run: dict[str, Any]) -> dict[str, dict[str, Any]]:
    driver = _dict(_dict(run.get("tool")).get("driver"))
    rules: dict[str, dict[str, Any]] = {}
    for rule in _list(driver.get("rules")):
        rule_id = _str(_dict(rule).get("id"))
        if rule_id:
            rules.setdefault(rule_id, rule)
    return rules


def _message(result: dict[str, Any], rule: dict[str, Any]) -> str:
    message = _dict(result.get("message"))
    text = _str(message.get("text")) or _str(message.get("markdown"))
    return text or _str(_dict(rule.get("shortDescription")).get("text"))


def _item(result: dict[str, Any], run: dict[str, Any], rules: dict[str, dict[str, Any]], project_dir: Path) -> _Item:
    rule_id = _str(result.get("ruleId")) or _str(_dict(result.get("rule")).get("id")) or "unknown-rule"
    rule = rules.get(rule_id, {})
    locations = _list(result.get("locations"))
    physical = _dict(_dict(locations[0] if locations else None).get("physicalLocation"))
    artifact = _dict(physical.get("artifactLocation"))
    region = _dict(physical.get("region"))
    bases = _dict(run.get("originalUriBaseIds"))
    base_uri = _str(_dict(bases.get(_str(artifact.get("uriBaseId")))).get("uri"))
    return _Item(
        rule_id=rule_id,
        severity=_severity(result, rule),
        path=normalise_path(_str(artifact.get("uri")), project_dir, base_uri),
        line=_pos_int(region.get("startLine")),
        column=_pos_int(region.get("startColumn")),
        end_line=_pos_int(region.get("endLine")),
        end_column=_pos_int(region.get("endColumn")),
        message=_message(result, rule),
        snippet=_str(_dict(region.get("snippet")).get("text")),
    )


def _items(doc: dict[str, Any], project_dir: Path) -> list[_Item]:
    items: list[_Item] = []
    for run in doc["runs"]:
        run_dict = _dict(run)
        rules = _rules_by_id(run_dict)
        for result in _list(run_dict.get("results")):
            if isinstance(result, dict):
                items.append(_item(result, run_dict, rules, project_dir))
    # File order: the order in the SARIF file can change between two runs,
    # the position in the source file does not. The sort is stable.
    items.sort(key=lambda i: (i.path, i.line or 0, i.column or 0))
    return items


# --------------------------------------------------------------------------
# From items to findings
# --------------------------------------------------------------------------


def _cut(text: str) -> str:
    return text[:MAX_TEXT]


def _code_context(item: _Item, kind: FindingKind, files: _SourceFiles) -> str:
    """The text a code finding is about. It goes into the fingerprint."""
    if kind is FindingKind.DEPENDENCY:
        match = _PACKAGE_RE.search(item.message)
        return match.group(1) if match else item.message
    line_text = files.line(item.path, item.line).strip()
    return line_text or item.snippet.strip() or item.message


def _code_findings(items: list[_Item], tool: str, kind: FindingKind, files: _SourceFiles, mask: SecretMask,
                   former_prefix: str = "") -> list[Finding]:
    seen: Counter[tuple[str, str, str]] = Counter()
    findings: list[Finding] = []
    for item in items:
        # Masked first: a known secret must not go into a fingerprint, not even hashed.
        context = mask.mask(_code_context(item, kind, files))
        key = (item.rule_id, item.path, " ".join(context.split()))
        occurrence = seen[key]
        seen[key] += 1
        snippet = context if kind is FindingKind.SAST and context != item.message else None
        findings.append(
            Finding(
                fingerprint=code_finding_fingerprint(tool, item.rule_id, item.path, context, occurrence),
                kind=kind,
                tool=tool,
                rule_id=item.rule_id,
                severity=item.severity,
                path=item.path,
                line=item.line,
                message=_cut(mask.mask(item.message)),
                snippet=_cut(snippet) if snippet else None,
                former=code_finding_fingerprint(tool, former_prefix + item.rule_id, item.path, context, occurrence) if former_prefix else "",
            )
        )
    return findings


def _secret_texts(item: _Item, files: _SourceFiles) -> list[str]:
    """The secret text of one result: from the snippet and from the project file."""
    texts: list[str] = []
    snippet = item.snippet.strip()
    if snippet and snippet not in _REDACTED_WORDS:
        texts.append(snippet)
        # A secret of many lines (a private key): each line is a secret too.
        parts = [part.strip() for part in snippet.splitlines()]
        if len(parts) > 1:
            texts.extend(parts)
    one_line = item.end_line is None or item.end_line == item.line
    if one_line and item.column is not None and item.end_column is not None and item.end_column > item.column:
        line_text = files.line(item.path, item.line)
        # SARIF: columns start at 1 and endColumn is the column AFTER the last character.
        texts.append(line_text[item.column - 1 : item.end_column - 1].strip())
    return [t for t in texts if t]


def _secret_findings(items: list[_Item], tool: str, mask: SecretMask) -> list[Finding]:
    seen: Counter[tuple[str, str]] = Counter()
    findings: list[Finding] = []
    for item in items:
        key = (item.rule_id, item.path)
        occurrence = seen[key]
        seen[key] += 1
        findings.append(
            Finding(
                fingerprint=secret_finding_fingerprint(tool, item.rule_id, item.path, occurrence),
                kind=FindingKind.SECRET,
                tool=tool,
                rule_id=item.rule_id,
                severity=item.severity,
                path=item.path,
                line=item.line,
                message=_cut(mask.mask(item.message)),
                snippet=None,  # rule: a secret is never stored
            )
        )
    return findings


def parse_sarif(
    path: Path,
    project_dir: Path,
    tool: str,
    kind: FindingKind,
    known_secrets: Sequence[str] = (),
    rules_prefix: str = "",
) -> ParsedSarif:
    """Read the SARIF file at ``path`` and return its findings.

    ``known_secrets`` are secret strings found earlier in the same run.
    They are masked in every message and snippet.
    ``rules_prefix`` is cut from the start of every rule name. Older versions kept it, so each finding also carries
    the fingerprint that it had then (``former``).
    Raises ``ValueError`` with a simple message when the file is not usable.
    """
    items = _items(_load(path), project_dir)
    if rules_prefix:
        items = [replace(item, rule_id=item.rule_id.removeprefix(rules_prefix) or item.rule_id) for item in items]
    files = _SourceFiles(project_dir)
    if kind is FindingKind.SECRET:
        secrets: list[str] = []
        for item in items:
            for text in _secret_texts(item, files):
                if text not in secrets:
                    secrets.append(text)
        mask = SecretMask([*secrets, *known_secrets])
        return ParsedSarif(findings=_secret_findings(items, tool, mask), secret_strings=secrets)
    mask = SecretMask(known_secrets)
    return ParsedSarif(findings=_code_findings(items, tool, kind, files, mask, rules_prefix))
