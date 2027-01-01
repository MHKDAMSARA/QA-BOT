from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from qa.models import FindingKind, ScannersConfig
from qa.paths import qa_home
from qa.redact import MASK_TEXT
from qa.scanners import (
    SAST_RULES_DIR,
    ScannerRunner,
    ScannerSpec,
    collect_secret_strings,
    fill_placeholders,
    get_spec,
    run_all,
    run_scanner,
    scanner_names,
)
from tests.helpers import LocalRunner

FIXTURES = Path(__file__).parent / 'fixtures' / 'sarif'
SECRET_1 = 'qa-test-secret-value-12345'
SECRET_2 = 'second-secret-0987654321'

FAKE_SCANNER = """\
import shutil, sys, time
mode, out, fixture = sys.argv[1], sys.argv[2], sys.argv[3]
if mode in ("ok", "found", "leak"):
    shutil.copy(fixture, out)
if mode == "leak":
    print("found secret qa-test-secret-value-12345")
    sys.stderr.write("qa-test-secret-value-12345")
if mode == "found":
    sys.exit(1)
if mode == "bad":
    sys.stderr.write("boom " * 200 + "token=qa-test-secret-value-12345 END")
    sys.exit(3)
if mode == "sleep":
    time.sleep(30)
if mode == "broken":
    open(out, "w").write("{not json")
"""


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / 'proj'
    (root / 'app').mkdir(parents=True)
    (root / 'app' / 'run.py').write_text('def a(data):\n\n    eval(data)\n\ndef b(data):\n\n    eval(data)\n')
    (root / 'config.py').write_text(f'import os\nAPI_KEY = "{SECRET_1}"\n\n\nTOKEN = "{SECRET_2}"\n')
    return root


@pytest.fixture
def script(tmp_path: Path) -> Path:
    path = tmp_path / 'fake_scanner.py'
    path.write_text(FAKE_SCANNER)
    return path


def _argv(script: Path, mode: str, fixture: str = 'semgrep.sarif') -> list[str]:
    return [sys.executable, str(script), mode, '{out}', str(FIXTURES / fixture), '--src={src}']


def _spec(
    script: Path, mode: str, kind: FindingKind = FindingKind.SAST, fixture: str = 'semgrep.sarif'
) -> ScannerSpec:
    return ScannerSpec(name='fake', kind=kind, binary=sys.executable, argv=_argv(script, mode, fixture))


def test_every_default_writes_sarif_and_scans_src() -> None:
    assert set(scanner_names()) == {'opengrep', 'semgrep', 'osv-scanner', 'betterleaks', 'gitleaks'}
    for name in scanner_names():
        spec = get_spec(name)
        assert spec.argv[0] == spec.binary == name
        assert sum('{out}' in item for item in spec.argv) == 1
        assert '{src}' in spec.argv
        assert 'sarif' in ' '.join(spec.argv)
        assert spec.source


def test_defaults_keep_online_features_off() -> None:
    semgrep = get_spec('semgrep').argv
    assert '--metrics=off' in semgrep and '--disable-version-check' in semgrep
    assert not [item for item in get_spec('opengrep').argv if 'metrics' in item or 'version' in item]
    for name in ('opengrep', 'semgrep'):
        assert 'auto' not in get_spec(name).argv
    assert '--offline' in get_spec('osv-scanner').argv
    for name in ('betterleaks', 'gitleaks'):
        assert not {'-v', '--validate', '-a', '--analyze'} & set(get_spec(name).argv)


def test_rules_and_database_are_in_the_tool_folder_on_windows() -> None:
    folder = qa_home() / 'scanners'
    rules = get_spec('opengrep').argv[3]
    env = get_spec('osv-scanner').env
    if os.name == 'nt':
        assert rules == str(folder / 'rules') and env == {
            'OSV_SCANNER_LOCAL_DB_CACHE_DIRECTORY': str(folder / 'osv-db')
        }
    else:
        assert rules == SAST_RULES_DIR and env == {}


def test_the_folder_of_the_rules_is_not_in_a_rule_name(project: Path, script: Path, tmp_path: Path) -> None:
    rules = tmp_path / 'rules'
    prefix = '.'.join(rules.parts[1:])
    sarif = tmp_path / 'in.sarif'
    sarif.write_text(
        json.dumps(
            {
                'version': '2.1.0',
                'runs': [
                    {
                        'tool': {'driver': {'name': 'x'}},
                        'results': [
                            {
                                'ruleId': f'{prefix}.{name}.eval-detected',
                                'level': 'error',
                                'message': {'text': 'eval'},
                                'locations': [
                                    {
                                        'physicalLocation': {
                                            'artifactLocation': {'uri': 'config.py'},
                                            'region': {'startLine': 1},
                                        }
                                    }
                                ],
                            }
                            for name in ('python', 'html')
                        ],
                    }
                ],
            }
        )
    )
    argv = [sys.executable, str(script), 'ok', '{out}', str(sarif), '--config', str(rules)]
    spec = ScannerSpec(name='opengrep', kind=FindingKind.SAST, binary=sys.executable, argv=argv)
    output = run_scanner(spec, project, LocalRunner(), tmp_path / 'out', 60)
    assert [f.rule_id for f in output.findings] == ['python.eval-detected', 'html.eval-detected']


def test_a_missing_database_is_not_called_not_installed(project: Path, tmp_path: Path) -> None:
    code = "import sys; print('no offline version of the OSV database is available', file=sys.stderr); sys.exit(127)"
    spec = ScannerSpec(
        name='osv-scanner',
        kind=FindingKind.DEPENDENCY,
        binary=sys.executable,
        argv=[sys.executable, '-c', code],
    )
    reason = run_scanner(spec, project, LocalRunner(), tmp_path / 'out', 60).not_tested[0].reason
    assert 'no offline vulnerability database' in reason and 'not installed' not in reason


def test_override_replaces_the_whole_command() -> None:
    spec = get_spec('gitleaks', {'gitleaks': ['/opt/gl', 'x', '{out}']})
    assert spec.argv == ['/opt/gl', 'x', '{out}'] and spec.binary == '/opt/gl'
    assert spec.kind is FindingKind.SECRET
    spec.argv.append('more')
    get_spec('gitleaks').argv.append('more')
    assert 'more' not in get_spec('gitleaks').argv and get_spec('gitleaks').binary == 'gitleaks'


def test_unknown_name_and_empty_override() -> None:
    with pytest.raises(KeyError):
        get_spec('nope')
    with pytest.raises(ValueError):
        get_spec('gitleaks', {'gitleaks': []})


def test_placeholders_are_replaced_as_plain_text() -> None:
    src, out = Path('/p r/src'), Path('/o/x.sarif')
    argv = fill_placeholders(['tool', '{src}', '--o={out}', '{other}', 'a b; rm'], src, out)
    assert argv == ['tool', str(src), f'--o={out}', '{other}', 'a b; rm']


def test_success_imports_findings(project: Path, script: Path, tmp_path: Path) -> None:
    runner = LocalRunner()
    out_dir = tmp_path / 'out'
    output = run_scanner(_spec(script, 'found'), project, runner, out_dir, 60)
    assert isinstance(run_scanner, ScannerRunner)
    assert output.not_tested == []
    assert len(output.findings) == 4
    assert output.command is not None and output.command.exit_code == 1
    assert (out_dir / 'fake.sarif').is_file()
    assert runner.calls[0][3] == str(out_dir / 'fake.sarif')
    assert runner.calls[0][5] == f'--src={project}'


def test_not_installed(project: Path, tmp_path: Path) -> None:
    spec = ScannerSpec(
        name='ghost', kind=FindingKind.DEPENDENCY, binary='qa-no-such-tool', argv=['qa-no-such-tool', '{src}']
    )
    output = run_scanner(spec, project, LocalRunner(), tmp_path / 'out', 60)
    assert output.findings == []
    assert [(n.area, n.reason) for n in output.not_tested] == [
        ('dependency scan', 'ghost is not installed in the sandbox.')
    ]


def test_bad_exit_code_gives_short_masked_reason(project: Path, script: Path, tmp_path: Path) -> None:
    output = run_scanner(
        _spec(script, 'bad'), project, LocalRunner(), tmp_path / 'out', 60, known_secrets=[SECRET_1]
    )
    reason = output.not_tested[0].reason
    assert output.findings == []
    assert 'exit code 3' in reason
    assert SECRET_1 not in reason and MASK_TEXT in reason
    assert len(reason) < 300 + 80
    assert SECRET_1 not in output.model_dump_json()


def test_no_output_file_and_old_file_is_not_imported(project: Path, script: Path, tmp_path: Path) -> None:
    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    (out_dir / 'fake.sarif').write_text((FIXTURES / 'semgrep.sarif').read_text())
    output = run_scanner(_spec(script, 'nofile'), project, LocalRunner(), out_dir, 60)
    assert output.findings == []
    assert output.not_tested[0].reason == 'fake wrote no SARIF file.'


def test_broken_sarif_file(project: Path, script: Path, tmp_path: Path) -> None:
    output = run_scanner(_spec(script, 'broken'), project, LocalRunner(), tmp_path / 'out', 60)
    assert output.findings == []
    assert 'not valid JSON' in output.not_tested[0].reason


def test_timeout(project: Path, script: Path, tmp_path: Path) -> None:
    output = run_scanner(_spec(script, 'sleep'), project, LocalRunner(), tmp_path / 'out', 1)
    assert output.findings == []
    assert output.not_tested[0].reason == 'fake did not finish in 1 seconds.'


def test_secret_scanner_keeps_no_secret(project: Path, script: Path, tmp_path: Path) -> None:
    out_dir = tmp_path / 'out'
    spec = _spec(script, 'leak', FindingKind.SECRET, 'gitleaks.sarif')
    output = run_scanner(spec, project, LocalRunner(), out_dir, 60)
    assert len(output.findings) == 2
    assert set(output.secret_strings) >= {SECRET_1, SECRET_2}
    for text in (output.model_dump_json(), json.dumps(output.model_dump()), repr(output)):
        assert SECRET_1 not in text and SECRET_2 not in text
    assert all(f.snippet is None for f in output.findings)
    assert not (out_dir / 'fake.sarif').exists()


def test_run_all_runs_secret_scanners_first_and_masks_later_output(
    project: Path, script: Path, tmp_path: Path
) -> None:
    sast_sarif = tmp_path / 'sast.sarif'
    sast_sarif.write_text(
        json.dumps(
            {
                'version': '2.1.0',
                'runs': [
                    {
                        'tool': {'driver': {'name': 'x'}},
                        'results': [
                            {
                                'ruleId': 'hardcoded-password',
                                'level': 'error',
                                'message': {'text': f'password {SECRET_1} in code'},
                                'locations': [
                                    {
                                        'physicalLocation': {
                                            'artifactLocation': {'uri': 'config.py'},
                                            'region': {'startLine': 2},
                                        }
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        )
    )
    config = ScannersConfig(
        timeout_s=60,
        commands={
            'opengrep': [sys.executable, str(script), 'ok', '{out}', str(sast_sarif)],
            'gitleaks': _argv(script, 'found', 'gitleaks.sarif'),
        },
    )
    runner = LocalRunner()
    outputs = run_all(
        ['opengrep', 'no-such-scanner', 'gitleaks', 'opengrep'], config, project, runner, tmp_path / 'out'
    )

    assert [o.scanner for o in outputs] == ['gitleaks', 'opengrep', 'no-such-scanner']
    assert len(runner.calls) == 2
    unknown = outputs[2]
    assert unknown.findings == [] and len(unknown.not_tested) == 1

    sast = outputs[1].findings[0]
    assert MASK_TEXT in sast.message and MASK_TEXT in (sast.snippet or '')
    assert set(collect_secret_strings(outputs)) >= {SECRET_1, SECRET_2}
    for output in outputs:
        assert SECRET_1 not in output.model_dump_json()
