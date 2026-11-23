"""Default command line of every scanner.

Rule (PLAN.md, section 9, rule 10): telemetry, update checks, login and
every online feature are OFF in every default command.

The person who updates a command must check the flags again in the
scanner's own docs and write the URL and the date into ``source``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from qa.models import FindingKind
from qa.scanners.base import ScannerSpec

# Opengrep and Semgrep need a local rule folder: the rule registry is an
# online feature and stays off. The sandbox image (or the fetch step) must
# put the rules at this path.
SAST_RULES_DIR = "/opt/qa/rules"

_DEFAULTS: dict[str, ScannerSpec] = {
    "opengrep": ScannerSpec(
        name="opengrep",
        kind=FindingKind.SAST,
        binary="opengrep",
        argv=[
            "opengrep", "scan",
            "--config", SAST_RULES_DIR,
            "--sarif-output={out}",
            "--metrics=off",
            "--disable-version-check",
            "--quiet",
            "{src}",
        ],
        ok_exit_codes=[0, 1],
        source=(
            "not verified. https://raw.githubusercontent.com/opengrep/opengrep/main/README.md "
            "(read 2026-11-23) lists no flags. Flags are the Semgrep 1.100 flags that Opengrep was forked from."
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
            "--output", "{out}",
            "--recursive",
            "{src}",
        ],
        # 1 = vulnerabilities found. 128 = no package files found (stays "not tested").
        ok_exit_codes=[0, 1],
        source=(
            "https://raw.githubusercontent.com/google/osv-scanner/main/docs/output.md (read 2026-11-23): "
            "'scan' and '--format sarif' checked. Not verified: 'source', '--offline', '--output', '--recursive'."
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
        source="not verified. Written from memory of the gitleaks README (v8.19+ 'dir' command), 2026-11-23.",
    ),
}


def scanner_names() -> list[str]:
    return list(_DEFAULTS)


def get_spec(name: str, overrides: Mapping[str, Sequence[str]] | None = None) -> ScannerSpec:
    """Default spec of a scanner, with the command from qa.toml on top.

    Raises ``KeyError`` for an unknown name and ``ValueError`` for an
    empty replacement command.
    """
    spec = _DEFAULTS[name].model_copy(deep=True)
    if overrides is None or name not in overrides:
        return spec
    argv = [str(item) for item in overrides[name]]
    if not argv:
        raise ValueError("The command for this scanner is empty.")
    return spec.model_copy(update={"argv": argv, "binary": argv[0], "source": "command from qa.toml"})
