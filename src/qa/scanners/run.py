from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from qa.models import FindingKind, NotTested, ScannersConfig
from qa.redact import SecretMask
from qa.runner import EXIT_NOT_FOUND, EXIT_TIMEOUT, CommandResult, CommandRunner
from qa.sarif import parse_sarif
from qa.scanners.base import ScannerSpec, ScanOutput
from qa.scanners.registry import get_spec

MAX_STDERR_IN_REASON = 300
MAX_KEPT_OUTPUT = 20_000
_NOT_KEPT = '[output of a secret scanner is not kept]'
_UNSAFE_NAME = re.compile(r'[^A-Za-z0-9._-]')


def fill_placeholders(argv: Sequence[str], src: Path, out: Path) -> list[str]:
    return [item.replace('{src}', str(src)).replace('{out}', str(out)) for item in argv]


def _safe_name(name: str) -> str:
    return _UNSAFE_NAME.sub('_', name)[:40] or 'scanner'


def _kept_command(result: CommandResult, kind: FindingKind, mask: SecretMask) -> CommandResult:
    if kind is FindingKind.SECRET:
        return result.model_copy(
            update={
                'stdout': _NOT_KEPT if result.stdout else '',
                'stderr': _NOT_KEPT if result.stderr else '',
            }
        )
    return result.model_copy(
        update={
            'stdout': mask.mask(result.stdout)[:MAX_KEPT_OUTPUT],
            'stderr': mask.mask(result.stderr)[:MAX_KEPT_OUTPUT],
        }
    )


def _exit_reason(spec: ScannerSpec, result: CommandResult, mask: SecretMask) -> str:
    reason = f'{spec.name} failed with exit code {result.exit_code}.'
    if spec.kind is FindingKind.SECRET:
        return reason
    detail = ' '.join(mask.mask(result.stderr).split())[-MAX_STDERR_IN_REASON:]
    return f'{reason} Last output: {detail}' if detail else reason


def _problem(
    spec: ScannerSpec, result: CommandResult, out_file: Path, timeout_s: int, mask: SecretMask
) -> str | None:
    if spec.name == 'osv-scanner' and 'no offline version of the OSV database' in result.stderr:
        return 'osv-scanner has no offline vulnerability database for these packages yet. See "The scanners on Windows" in docs/reference.md.'
    if result.exit_code == EXIT_NOT_FOUND:
        return f'{spec.name} is not installed in the sandbox.'
    if result.timed_out or result.exit_code == EXIT_TIMEOUT:
        return f'{spec.name} did not finish in {timeout_s} seconds.'
    if result.exit_code not in spec.ok_exit_codes:
        return _exit_reason(spec, result, mask)
    if out_file.is_symlink() or not out_file.is_file():
        return f'{spec.name} wrote no SARIF file.'
    return None


def _rules_prefix(spec: ScannerSpec) -> str:
    if '--config' not in spec.argv[:-1]:
        return ''
    parts = Path(spec.argv[spec.argv.index('--config') + 1]).parts[1:]
    return '.'.join(parts) + '.' if parts else ''


def _remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def run_scanner(
    spec: ScannerSpec,
    project_dir: Path,
    runner: CommandRunner,
    out_dir: Path,
    timeout_s: int,
    known_secrets: Sequence[str] = (),
) -> ScanOutput:
    area = f'{spec.kind.value} scan'
    mask = SecretMask(known_secrets)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f'{_safe_name(spec.name)}.sarif'
    _remove(out_file)

    argv = fill_placeholders(spec.argv, project_dir, out_file)
    result = runner.run(argv, cwd=project_dir, writable_dirs=[out_dir], timeout_s=timeout_s, env=spec.env)
    output = ScanOutput(scanner=spec.name, command=_kept_command(result, spec.kind, mask))
    try:
        problem = _problem(spec, result, out_file, timeout_s, mask)
        if problem is None:
            try:
                parsed = parse_sarif(
                    out_file, project_dir, spec.name, spec.kind, known_secrets, _rules_prefix(spec)
                )
            except ValueError as exc:
                problem = f'{spec.name} wrote a SARIF file that cannot be used. {exc}'
            else:
                output.findings = parsed.findings
                output.secret_strings = parsed.secret_strings
        if problem is not None:
            output.not_tested.append(NotTested(area=area, reason=problem))
    finally:
        if spec.kind is FindingKind.SECRET:
            _remove(out_file)
    return output


def _order(names: Sequence[str], config: ScannersConfig) -> list[tuple[str, ScannerSpec | None]]:
    specs: list[tuple[str, ScannerSpec | None]] = []
    for name in dict.fromkeys(names):
        try:
            specs.append((name, get_spec(name, config.commands)))
        except (KeyError, ValueError):
            specs.append((name, None))
    specs.sort(key=lambda pair: 0 if pair[1] is not None and pair[1].kind is FindingKind.SECRET else 1)
    return specs


def run_all(
    names: Sequence[str],
    config: ScannersConfig,
    project_dir: Path,
    runner: CommandRunner,
    out_dir: Path,
) -> list[ScanOutput]:
    outputs: list[ScanOutput] = []
    secrets: list[str] = []
    for name, spec in _order(names, config):
        if spec is None:
            reason = 'This scanner name is not known, or its command in qa.toml is empty.'
            outputs.append(
                ScanOutput(scanner=_safe_name(name), not_tested=[NotTested(area='scan', reason=reason)])
            )
            continue
        output = run_scanner(spec, project_dir, runner, out_dir, config.timeout_s, known_secrets=secrets)
        secrets.extend(s for s in output.secret_strings if s not in secrets)
        outputs.append(output)
    return outputs


def collect_secret_strings(outputs: Sequence[ScanOutput]) -> list[str]:
    return list(dict.fromkeys(s for output in outputs for s in output.secret_strings))
