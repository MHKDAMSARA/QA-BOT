"""A small code audit for Python, built in: lines that are often a security problem.

It needs no extra program, so it also works on a weak machine. It reads
the code tree (``ast``); it runs nothing. The big scanners (opengrep,
semgrep) find much more, and are used when they are installed.

What it reports:

* ``eval`` and ``exec`` (text run as code),
* a command through the shell (``shell=True``, ``os.system``, ``os.popen``),
* ``pickle`` and ``marshal`` loads, ``yaml.load`` without a safe loader,
* ``verify=False`` (no certificate check),
* a password, key or token written in the code (its value is never kept),
* ``md5`` and ``sha1``,
* debug mode turned on in the code,
* ``tempfile.mktemp``.

Test files are skipped: a test may do such things on purpose.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from qa.fingerprint import code_finding_fingerprint
from qa.models import Finding, FindingKind, NotTested, ProofLevel, Severity
from qa.mutation import is_test_file
from qa.safe_text import one_line

TOOL = "qa-code"
AREA = "code audit"
MAX_FILE_BYTES = 400_000
MAX_FILES = 3000
_SKIP_DIRS = frozenset({".git", ".venv", "venv", "env", "node_modules", "site-packages", "__pycache__", "build", "dist", ".tox"})
_SECRET_NAME = re.compile(r"(?i)(password|passwd|pwd|secret|api_?key|access_?key|private_?key|token|auth_?key)")
_PLACEHOLDER = re.compile(r"(?i)^(|x+|\*+|changeme|change[-_ ]?me|example|placeholder|dummy|test|none|null|your[-_ ].*|<.*>|\$\{.*\}|%\(.*\)s|\{.*\})$")
_SEVERITY = {
    "eval": Severity.HIGH,
    "shell": Severity.HIGH,
    "pickle": Severity.HIGH,
    "yaml-load": Severity.HIGH,
    "no-verify": Severity.MEDIUM,
    "secret": Severity.HIGH,
    "weak-hash": Severity.LOW,
    "debug": Severity.MEDIUM,
    "temp-file": Severity.LOW,
}
_WORDS = {
    "eval": "Text is run as Python code with {name}.",
    "shell": "A command runs through the shell ({name}).",
    "pickle": "Data is loaded with {name}, which can run code that is inside the data.",
    "yaml-load": "YAML is loaded with yaml.load without a safe loader.",
    "no-verify": "The certificate check is turned off (verify=False).",
    "secret": "A value that looks like a password or key is written in the code ({name}). The value is not shown here.",
    "weak-hash": "The weak hash {name} is used.",
    "debug": "Debug mode is turned on in the code ({name}).",
    "temp-file": "tempfile.mktemp is used.",
}


def _call_name(node: ast.Call) -> str:
    """"os.system", "eval", "yaml.load"... for a call, or ""."""
    parts: list[str] = []
    target: ast.expr = node.func
    while isinstance(target, ast.Attribute):
        parts.append(target.attr)
        target = target.value
    if isinstance(target, ast.Name):
        parts.append(target.id)
    return ".".join(reversed(parts))


def _keyword(node: ast.Call, name: str) -> ast.expr | None:
    return next((item.value for item in node.keywords if item.arg == name), None)


def _is_true(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _is_false(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


def _target_names(node: ast.Assign | ast.AnnAssign) -> list[str]:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    names: list[str] = []
    for target in targets:
        if isinstance(target, ast.Name):
            names.append(target.id)
        elif isinstance(target, ast.Attribute):
            names.append(target.attr)
    return names


def check_source(source: str) -> list[tuple[str, int, str]]:
    """The problems of one file: (rule, line, a name for the message). Raises SyntaxError for code that is not Python."""
    found: list[tuple[str, int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            name = _call_name(node)
            short = name.rsplit(".", 1)[-1]
            if name in ("eval", "exec", "builtins.eval", "builtins.exec"):
                found.append(("eval", node.lineno, name))
            elif name in ("os.system", "os.popen") or (_is_true(_keyword(node, "shell")) and short in ("run", "call", "Popen", "check_call", "check_output")):
                found.append(("shell", node.lineno, name if name.startswith("os.") else f"{name}(shell=True)"))
            elif name in ("pickle.load", "pickle.loads", "cPickle.loads", "marshal.loads", "dill.loads"):
                found.append(("pickle", node.lineno, name))
            elif name == "yaml.load":
                loader = _keyword(node, "Loader") or (node.args[1] if len(node.args) > 1 else None)
                loader_name = ast.unparse(loader) if loader is not None else ""
                if "Safe" not in loader_name and "Base" not in loader_name:
                    found.append(("yaml-load", node.lineno, name))
            elif _is_false(_keyword(node, "verify")):
                found.append(("no-verify", node.lineno, name))
            elif name in ("hashlib.md5", "hashlib.sha1") or (name == "hashlib.new" and node.args and isinstance(node.args[0], ast.Constant) and str(node.args[0].value).lower() in ("md5", "sha1")):
                found.append(("weak-hash", node.lineno, short if short != "new" else str(node.args[0].value)))  # type: ignore[union-attr]
            elif name == "tempfile.mktemp":
                found.append(("temp-file", node.lineno, name))
            elif short == "run" and _is_true(_keyword(node, "debug")):
                found.append(("debug", node.lineno, f"{name}(debug=True)"))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            names = _target_names(node)
            value = node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                text = value.value.strip()
                for target in names:
                    if _SECRET_NAME.search(target) and len(text) >= 8 and not _PLACEHOLDER.match(text) and " " not in text:
                        found.append(("secret", node.lineno, target))
            elif _is_true(value) and any(target in ("DEBUG", "debug") for target in names):
                found.append(("debug", node.lineno, names[0]))
    return found


def secret_values(source: str) -> list[str]:
    """The values of the passwords and keys written in the code. Only for the mask of the run."""
    values: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            text = node.value.value.strip()
            if any(_SECRET_NAME.search(name) for name in _target_names(node)) and len(text) >= 8 and not _PLACEHOLDER.match(text) and " " not in text:
                values.append(text)
    return values


def _files(root: Path) -> list[Path]:
    found: list[Path] = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if any(part in _SKIP_DIRS for part in relative.parts) or is_test_file(relative.as_posix()):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        found.append(path)
        if len(found) >= MAX_FILES:
            break
    return found


def audit(root: Path) -> tuple[list[Finding], list[NotTested], list[str]]:
    """Read every Python file of the project and report the problems.

    The third part: the values of the passwords that were found. They are
    only for the mask of the run (so the code index hides them). Never keep them.
    """
    findings: list[Finding] = []
    secrets: list[str] = []
    unread = 0
    for path in _files(root):
        relative = path.relative_to(root).as_posix()
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                unread += 1
                continue
            source = path.read_bytes().decode("utf-8")
            problems = check_source(source)
            secrets += secret_values(source)
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError, RecursionError):
            unread += 1
            continue
        lines = source.splitlines()
        seen: dict[tuple[str, str], int] = {}
        for rule, line, name in sorted(problems, key=lambda item: (item[1], item[0])):
            code = lines[line - 1].strip() if 0 < line <= len(lines) else ""
            # A secret line is never kept: not in the snippet and not in the ID.
            context = f"{rule}:{name}" if rule == "secret" else code
            occurrence = seen.get((rule, context), 0)
            seen[(rule, context)] = occurrence + 1
            findings.append(
                Finding(
                    fingerprint=code_finding_fingerprint(TOOL, f"code.{rule}", relative, context, occurrence),
                    kind=FindingKind.SAST,
                    tool=TOOL,
                    rule_id=f"code.{rule}",
                    severity=_SEVERITY[rule],
                    path=relative,
                    line=line,
                    message=_WORDS[rule].format(name=one_line(name, 80)),
                    snippet=None if rule == "secret" else one_line(code, 200),
                    proof_level=ProofLevel.TOOL_REPORTED,
                )
            )
    notes = [NotTested(area=AREA, reason=f"{unread} Python file(s) could not be read.")] if unread else []
    return findings, notes, secrets
