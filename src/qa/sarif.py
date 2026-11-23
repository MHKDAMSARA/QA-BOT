"""Read a SARIF 2.1.0 file written by a scanner and turn it into findings.

Everything in the file is untrusted text. Paths never leave the project
folder, text is cut, and the text of a secret is never put into a Finding.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlparse

from qa.fingerprint import code_finding_fingerprint, secret_finding_fingerprint
from qa.models import Finding, FindingKind, Severity
from qa.redact import SecretMask

MAX_SARIF_BYTES = 50 * 1024 * 1024
MAX_SOURCE_BYTES = 5 * 1024 * 1024
MAX_MESSAGE = 500
MAX_SNIPPET = 500


@dataclass
class ParsedSarif:
    findings: list[Finding] = field(default_factory=list)
    secret_strings: list[str] = field(default_factory=list)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _as_str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _cut(text: str, limit: int) -> str:
    text = "".join(ch if ch.isprintable() or ch in "\n\t" else " " for ch in text)
    return text if len(text) <= limit else text[:limit]


def normalise_path(uri: str, project_dir: Path) -> str:
    """Path relative to the project, forward slashes, never with "..".

    A path outside the project keeps its own parts, without "..".
    """
    text = uri.strip()
    if text.startswith("file:"):
        text = unquote(urlparse(text).path)
        # "file:///C:/x" gives "/C:/x"
        if len(text) > 2 and text[0] == "/" and text[2] == ":":
            text = text[1:]
    else:
        text = unquote(text)
    text = text.replace("\\", "/")
    root = str(project_dir.resolve()).replace("\\", "/").rstrip("/")
    if text.lower().startswith(root.lower() + "/"):
        text = text[len(root) + 1 :]
    parts = [p for p in PurePosixPath(text).parts if p not in ("..", ".", "/") and not p.endswith(":")]
    parts = [p.lstrip("/") for p in parts if p.strip("/")]
    return "/".join(parts)


def _severity(result: dict[str, Any], rule: dict[str, Any]) -> Severity:
    for props in (_as_dict(result.get("properties")), _as_dict(rule.get("properties"))):
        raw = props.get("security-severity")
        try:
            score = float(raw)
        except (TypeError, ValueError):
            continue
        if score >= 9:
            return Severity.CRITICAL
        if score >= 7:
            return Severity.HIGH
        if score >= 4:
            return Severity.MEDIUM
        if score > 0:
            return Severity.LOW
    level = _as_str(result.get("level")) or _as_str(_as_dict(rule.get("defaultConfiguration")).get("level"))
    return {"error": Severity.HIGH, "warning": Severity.MEDIUM, "note": Severity.LOW}.get(level, Severity.UNKNOWN)


class _Sources:
    """Reads project files (only inside the project), with a small cache."""

    def __init__(self, project_dir: Path) -> None:
        self._root = project_dir.resolve()
        self._cache: dict[str, list[str] | None] = {}

    def lines(self, rel_path: str) -> list[str] | None:
        if rel_path not in self._cache:
            self._cache[rel_path] = self._read(rel_path)
        return self._cache[rel_path]

    def _read(self, rel_path: str) -> list[str] | None:
        if not rel_path:
            return None
        try:
            path = (self._root / rel_path).resolve()
            if not path.is_relative_to(self._root) or not path.is_file():
                return None
            if path.stat().st_size > MAX_SOURCE_BYTES:
                return None
            return path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return None

    def line(self, rel_path: str, number: int | None) -> str:
        lines = self.lines(rel_path)
        if lines is None or number is None or not 1 <= number <= len(lines):
            return ""
        return lines[number - 1]


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _secret_text(region: dict[str, Any], source_line: str) -> list[str]:
    found: list[str] = []
    snippet = _as_str(_as_dict(region.get("snippet")).get("text")).strip()
    if snippet and "REDACTED" not in snippet:
        found.append(snippet)
    start, end = _int(region.get("startColumn")), _int(region.get("endColumn"))
    same_line = region.get("endLine") in (None, region.get("startLine"))
    if source_line and start and end and end > start and same_line:
        piece = source_line[start - 1 : end - 1].strip()
        if piece:
            found.append(piece)
    return found


def _dependency_context(result: dict[str, Any], message: str) -> str:
    props = _as_dict(result.get("properties"))
    for key in ("package", "purl", "packageName"):
        if _as_str(props.get(key)):
            return _as_str(props.get(key))
    return message


def load_sarif(path: Path) -> dict[str, Any]:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ValueError("The scanner result file could not be read.") from exc
    if size > MAX_SARIF_BYTES:
        raise ValueError("The scanner result file is larger than 50 MB. It was not read.")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, ValueError) as exc:
        raise ValueError("The scanner result file is not valid JSON.") from exc
    if not isinstance(data, dict) or not isinstance(data.get("runs"), list):
        raise ValueError("The scanner result file is not a SARIF file.")
    return data


def parse_sarif(path: Path, project_dir: Path, tool: str, kind: FindingKind) -> ParsedSarif:
    data = load_sarif(path)
    sources = _Sources(project_dir)
    rows: list[dict[str, Any]] = []
    secrets: list[str] = []

    for run in _as_list(data.get("runs")):
        run = _as_dict(run)
        rules = {
            _as_str(_as_dict(r).get("id")): _as_dict(r)
            for r in _as_list(_as_dict(_as_dict(run.get("tool")).get("driver")).get("rules"))
        }
        for result in _as_list(run.get("results")):
            result = _as_dict(result)
            rule_id = _cut(_as_str(result.get("ruleId")) or "unknown-rule", 200)
            locations = _as_list(result.get("locations"))
            physical = _as_dict(_as_dict(locations[0] if locations else {}).get("physicalLocation"))
            region = _as_dict(physical.get("region"))
            rel_path = normalise_path(_as_str(_as_dict(physical.get("artifactLocation")).get("uri")), project_dir)
            line = _int(region.get("startLine"))
            source_line = sources.line(rel_path, line)
            message = _as_str(_as_dict(result.get("message")).get("text"))
            snippet = _as_str(_as_dict(region.get("snippet")).get("text"))
            if kind is FindingKind.SECRET:
                secrets.extend(_secret_text(region, source_line))
            rows.append(
                {
                    "rule_id": rule_id,
                    "severity": _severity(result, rules.get(rule_id, {})),
                    "path": rel_path,
                    "line": line,
                    "message": message,
                    "snippet": snippet,
                    "source_line": source_line,
                    "context": _dependency_context(result, message),
                }
            )

    mask = SecretMask(secrets)
    rows.sort(key=lambda r: (r["path"], r["line"] or 0, r["rule_id"]))
    seen: dict[tuple[str, ...], int] = {}
    findings: list[Finding] = []
    for row in rows:
        if kind is FindingKind.SECRET:
            key = (row["rule_id"], row["path"])
            occurrence = seen.get(key, 0)
            fingerprint = secret_finding_fingerprint(tool, row["rule_id"], row["path"], occurrence)
            snippet = None
            message = f"A secret was found by rule {row['rule_id']}."
        else:
            if kind is FindingKind.DEPENDENCY:
                context = row["context"]
            else:
                context = row["source_line"] or row["snippet"] or row["message"]
            key = (row["rule_id"], row["path"], context)
            occurrence = seen.get(key, 0)
            fingerprint = code_finding_fingerprint(tool, row["rule_id"], row["path"], context, occurrence)
            snippet = _cut(row["snippet"] or row["source_line"], MAX_SNIPPET) or None
            message = _cut(row["message"], MAX_MESSAGE)
        seen[key] = occurrence + 1
        findings.append(
            Finding(
                fingerprint=fingerprint,
                kind=kind,
                tool=tool,
                rule_id=row["rule_id"],
                severity=row["severity"],
                path=mask.mask_str(row["path"]),
                line=row["line"],
                message=mask.mask_str(message),
                snippet=mask.mask(snippet),
            )
        )
    return ParsedSarif(findings=findings, secret_strings=secrets)
