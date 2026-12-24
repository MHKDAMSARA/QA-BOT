"""Default command line of every scanner.

Rule (PLAN.md, section 9, rule 10): telemetry, update checks, login and
every online feature are OFF in every default command.

The person who updates a command must check the flags again in the
scanner's own docs and write the URL and the date into ``source``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence

from qa.models import FindingKind
from qa.paths import qa_home
from qa.scanners.base import ScannerSpec

# Opengrep and Semgrep need a local rule folder: the rule registry is an
# online feature and stays off. The sandbox image (or the fetch step) must
# put the rules at this path.
SAST_RULES_DIR = "/opt/qa/rules"


def _on_this_machine(spec: ScannerSpec) -> ScannerSpec:
    """Windows has no container sandbox, so there is no image with the rules and the vulnerability database.
    There they are in the tool folder: scanners/rules and scanners/osv-db."""
    if os.name != "nt":
        return spec
    folder = qa_home() / "scanners"
    argv = [str(folder / "rules") if item == SAST_RULES_DIR else item for item in spec.argv]
    env = {"OSV_SCANNER_LOCAL_DB_CACHE_DIRECTORY": str(folder / "osv-db")} if spec.name == "osv-scanner" else {}
    return spec.model_copy(update={"argv": argv, "env": env})


_DEFAULTS: dict[str, ScannerSpec] = {
    "opengrep": ScannerSpec(
        name="opengrep",
        kind=FindingKind.SAST,
        binary="opengrep",
        argv=[
            "opengrep", "scan",
            "--config", SAST_RULES_DIR,
            "--sarif-output={out}",
            "--quiet",
            "{src}",
        ],
        ok_exit_codes=[0, 1],
        source=(
            "Run for real with Opengrep 2.2.0 on Windows, 2026-12-24. Its 'scan --help' has no option for metrics "
            "or a version check any more, and it refuses the old Semgrep options for them."
        ),
    ),
    "semgrep": ScannerSpec(
        name="semgrep",
        kind=FindingKind.SAST,
        binary="semgrep",
        argv=[
            "semgrep", "scan",
            "--config", SAST_RULES_DIR,
            "--sarif-output={out}",
            "--metrics=off",
            "--disable-version-check",
            "--quiet",
            "{src}",
        ],
        ok_exit_codes=[0, 1],
        source="not verified. Written from memory of the Semgrep CLI reference (semgrep scan --help), 2026-11-23.",
    ),
    "osv-scanner": ScannerSpec(
        name="osv-scanner",
        kind=FindingKind.DEPENDENCY,
        binary="osv-scanner",
        argv=[
            "osv-scanner", "scan", "source",
            "--offline",
            "--format", "sarif",
            "--output-file", "{out}",
            "--recursive",
            "{src}",
        ],
        # 1 = vulnerabilities found. 128 = no package files found (stays "not tested").
        ok_exit_codes=[0, 1],
        source=(
            "Run for real with osv-scanner 2.8.1 on Windows, 2026-12-24 ('--output' is deprecated there)."
        ),
    ),
    "betterleaks": ScannerSpec(
        name="betterleaks",
        kind=FindingKind.SECRET,
        binary="betterleaks",
        # No --validate and no --analyze: they send found secrets to online services.
        argv=[
            "betterleaks", "--no-banner", "fs", "{src}",
            "--report-format", "sarif",
            "--report-path", "{out}",
        ],
        ok_exit_codes=[0, 1],
        source=(
            "https://raw.githubusercontent.com/betterleaks/betterleaks/main/README.md (read 2026-11-23): "
            "'fs <path>', '--no-banner' and 'no online validation without -v/-a' checked. "
            "Not verified: '--report-format', '--report-path' (taken from gitleaks), exit code 1 on findings."
        ),
    ),
    "gitleaks": ScannerSpec(
        name="gitleaks",
        kind=FindingKind.SECRET,
        binary="gitleaks",
        argv=[
            "gitleaks", "dir", "{src}",
            "--report-format", "sarif",
            "--report-path", "{out}",
            "--no-banner",
        ],
        ok_exit_codes=[0, 1],
        source="Run for real with gitleaks 8.30.1 on Windows, 2026-12-24.",
    ),
}


def scanner_names() -> list[str]:
    return list(_DEFAULTS)


def get_spec(name: str, overrides: Mapping[str, Sequence[str]] | None = None) -> ScannerSpec:
    """Default spec of a scanner, with the command from qa.toml on top.

    Raises ``KeyError`` for an unknown name and ``ValueError`` for an
    empty replacement command.
    """
    spec = _on_this_machine(_DEFAULTS[name].model_copy(deep=True))
    if overrides is None or name not in overrides:
        return spec
    argv = [str(item) for item in overrides[name]]
    if not argv:
        raise ValueError("The command for this scanner is empty.")
    return spec.model_copy(update={"argv": argv, "binary": argv[0], "source": "command from qa.toml"})
