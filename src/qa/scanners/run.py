"""Start scanners through a CommandRunner and import their SARIF files."""

from __future__ import annotations

from pathlib import Path

from qa.models import FindingKind, NotTested, ScannersConfig
from qa.runner import EXIT_NOT_FOUND, CommandRunner
from qa.sarif import parse_sarif
from qa.scanners.base import ScanOutput, ScannerSpec
from qa.scanners.registry import get_spec

_AREA = {
    FindingKind.SAST: "code scan",
    FindingKind.DEPENDENCY: "dependency scan",
    FindingKind.SECRET: "secret scan",
}


def area_for(kind: FindingKind) -> str:
    return _AREA.get(kind, "scan")


def _fill(argv: list[str], src: Path, out: Path) -> list[str]:
    return [a.replace("{src}", str(src)).replace("{out}", str(out)) for a in argv]


def run_scanner(
    spec: ScannerSpec,
    project_dir: Path,
    runner: CommandRunner,
    out_dir: Path,
    timeout_s: int,
) -> ScanOutput:
    out_dir.mkdir(parents=True, exist_ok=True)
    sarif_path = out_dir / f"{spec.name}.sarif"
    sarif_path.unlink(missing_ok=True)  # never read the file of an older run
    area = area_for(spec.kind)

    def skipped(reason: str) -> ScanOutput:
        return ScanOutput(scanner=spec.name, not_tested=[NotTested(area=area, reason=reason)], command=result)

    result = None
    result = runner.run(
        _fill(spec.argv, project_dir, sarif_path),
        cwd=project_dir,
        writable_dirs=[out_dir],
        timeout_s=timeout_s,
    )
    # Tool output can hold a secret: it is not kept.
    result = result.model_copy(update={"stdout": "", "stderr": ""})

    if result.exit_code == EXIT_NOT_FOUND:
        return skipped(f"{spec.name} is not installed in the sandbox.")
    if result.timed_out:
        return skipped(f"{spec.name} did not finish in {timeout_s} seconds.")
    if result.exit_code not in spec.ok_exit_codes:
        return skipped(f"{spec.name} stopped with exit code {result.exit_code}. Check its command in qa.toml.")
    if not sarif_path.is_file():
        return skipped(f"{spec.name} did not write a result file.")
    try:
        parsed = parse_sarif(sarif_path, project_dir, spec.name, spec.kind)
    except ValueError as exc:
        return skipped(f"The result of {spec.name} could not be read. {exc}")
    return ScanOutput(
        scanner=spec.name,
        findings=parsed.findings,
        command=result,
        secret_strings=parsed.secret_strings,
    )


def run_all(
    config: ScannersConfig,
    project_dir: Path,
    runner: CommandRunner,
    out_dir: Path,
) -> list[ScanOutput]:
    """Run every enabled scanner. Secret scanners run first."""
    specs: list[ScannerSpec] = []
    outputs: list[ScanOutput] = []
    for name in dict.fromkeys(config.enabled):
        try:
            specs.append(get_spec(name, config.commands))
        except KeyError as exc:
            outputs.append(ScanOutput(scanner=name, not_tested=[NotTested(area="scan", reason=str(exc.args[0]))]))
    specs.sort(key=lambda s: s.kind is not FindingKind.SECRET)
    for spec in specs:
        outputs.append(run_scanner(spec, project_dir, runner, out_dir, config.timeout_s))
    return outputs
