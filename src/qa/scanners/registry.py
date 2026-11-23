"""Default commands for the known scanners.

IMPORTANT: these default command lines were written from memory of each
tool's documentation. They were NOT run against the real tools (none is
installed on the build machine). Check them once on your machine. If a flag
is wrong for your version, set the full command in qa.toml:

    [scanners.commands]
    opengrep = ["opengrep", "scan", "...", "{src}"]

Placeholders: "{src}" = project folder, "{out}" = SARIF file to write.
Online features, telemetry and update checks are off in every default.
"""

from __future__ import annotations

from collections.abc import Mapping

from qa.models import FindingKind
from qa.scanners.base import ScannerSpec

_NOT_VERIFIED = "not verified: written from the tool's documentation, not run"

_DEFAULTS: dict[str, ScannerSpec] = {
    # Rules must be local files: the sandbox has no network. Put them in
    # ".semgrep/" in the project, or change the command in qa.toml.
    "opengrep": ScannerSpec(
        name="opengrep",
        kind=FindingKind.SAST,
        binary="opengrep",
        argv=["opengrep", "scan", "--config", "{src}/.semgrep", "--sarif", "--output", "{out}", "--quiet", "{src}"],
        source=_NOT_VERIFIED,
    ),
    "semgrep": ScannerSpec(
        name="semgrep",
        kind=FindingKind.SAST,
        binary="semgrep",
        argv=[
            "semgrep", "scan", "--config", "{src}/.semgrep", "--metrics=off", "--disable-version-check",
            "--sarif", "--output", "{out}", "--quiet", "{src}",
        ],
        source=_NOT_VERIFIED,
    ),
    # "--offline" keeps your package list on your machine. It needs a local
    # copy of the vulnerability database (see the osv-scanner documentation).
    "osv-scanner": ScannerSpec(
        name="osv-scanner",
        kind=FindingKind.DEPENDENCY,
        binary="osv-scanner",
        argv=["osv-scanner", "scan", "source", "--offline", "--recursive", "--format", "sarif", "--output", "{out}", "{src}"],
        source=_NOT_VERIFIED,
    ),
    # "--redact" keeps the secret out of the result file.
    "betterleaks": ScannerSpec(
        name="betterleaks",
        kind=FindingKind.SECRET,
        binary="betterleaks",
        argv=["betterleaks", "dir", "{src}", "--report-format", "sarif", "--report-path", "{out}", "--redact", "--no-banner"],
        source=_NOT_VERIFIED,
    ),
    "gitleaks": ScannerSpec(
        name="gitleaks",
        kind=FindingKind.SECRET,
        binary="gitleaks",
        argv=["gitleaks", "dir", "{src}", "--report-format", "sarif", "--report-path", "{out}", "--redact", "--no-banner"],
        source=_NOT_VERIFIED,
    ),
}


def known_scanners() -> list[str]:
    return sorted(_DEFAULTS)


def get_spec(name: str, overrides: Mapping[str, list[str]] | None = None) -> ScannerSpec:
    """The spec for ``name``. Raises ``KeyError`` for an unknown scanner.

    ``overrides`` is ``scanners.commands`` from qa.toml: a full command
    that replaces the default one.
    """
    spec = _DEFAULTS.get(name)
    if spec is None:
        raise KeyError(f'There is no scanner "{name}". Known scanners: {", ".join(known_scanners())}.')
    command = (overrides or {}).get(name)
    if command:
        return spec.model_copy(update={"argv": list(command), "binary": command[0], "source": "qa.toml"})
    return spec.model_copy()
