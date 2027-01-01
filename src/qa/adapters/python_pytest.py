from __future__ import annotations

import configparser
import json
import math
import os
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path

from qa.adapters.base import TestRunOutput
from qa.coverage_xml import parse_coverage_xml
from qa.models import CoverageFile, NotTested, TestOutcome, TestResult, TestsConfig
from qa.runner import EXIT_NOT_FOUND, EXIT_TIMEOUT, CommandResult, CommandRunner

DEFAULT_COMMAND = ['python', '-m', 'pytest']

PLUGIN_MODULE = 'qa_pytest_report'
REPORT_ENV = 'QA_PYTEST_REPORT_FILE'

RESULTS_FILE = 'pytest-results.jsonl'
JUNIT_FILE = 'junit.xml'
COVERAGE_XML_FILE = 'coverage.xml'
COVERAGE_DATA_FILE = '.coverage'

PYTEST_OK = 0
PYTEST_TESTS_FAILED = 1
PYTEST_INTERRUPTED = 2
PYTEST_INTERNAL_ERROR = 3
PYTEST_USAGE_ERROR = 4
PYTEST_NO_TESTS = 5
PYTEST_TOO_MANY_WARNINGS = 6

_COMPLETE_EXIT_CODES = (PYTEST_OK, PYTEST_TESTS_FAILED, PYTEST_TOO_MANY_WARNINGS)

_EXIT_REASONS: dict[int, str] = {
    PYTEST_INTERRUPTED: (
        'pytest stopped early (exit code 2), for example after a collection error. Some tests did not run.'
    ),
    PYTEST_INTERNAL_ERROR: 'pytest had an internal error (exit code 3). Some tests may not have run.',
    PYTEST_USAGE_ERROR: 'pytest did not accept the command line (exit code 4). No test was run.',
    PYTEST_NO_TESTS: 'pytest found no tests to run (exit code 5).',
}

_OUTCOMES: dict[str, TestOutcome] = {
    'passed': TestOutcome.PASSED,
    'failed': TestOutcome.FAILED,
    'error': TestOutcome.ERROR,
    'skipped': TestOutcome.SKIPPED,
}

_MAX_RESULT_BYTES = 200 * 1024 * 1024
_MAX_CONFIG_BYTES = 1024 * 1024
_MAX_TEST_ID = 4000
_MAX_MESSAGE = 300
_MAX_EXCEPTION_TYPE = 200
_MAX_TOP_FRAME = 500

_SKIP_DIRS = frozenset({'node_modules', 'venv', '__pycache__', 'build', 'dist'})


_PLUGIN_SOURCE = r"""import json
import os

import pytest

_MAX_MESSAGE = 300

_report_file = os.environ.get("QA_PYTEST_REPORT_FILE", "")
_state = {"root": ""}
_open_tests = {}


def pytest_configure(config):
    _state["root"] = os.path.realpath(str(config.rootpath))
    _append("")


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    record = _open_tests.setdefault(report.nodeid, _new_record(report.nodeid))
    record["duration_s"] += report.duration
    _add_phase(record, report, call.excinfo)
    if report.when == "teardown":
        _write(_open_tests.pop(report.nodeid))


def pytest_exception_interact(node, call, report):
    if isinstance(report, pytest.CollectReport) and report.failed:
        record = _new_record(report.nodeid or "collection")
        record["outcome"] = "error"
        record.update(_error_details(report, call.excinfo))
        _write(record)


def pytest_collectreport(report):
    if report.skipped:
        record = _new_record(report.nodeid or "collection")
        record["outcome"] = "skipped"
        record["message"] = _skip_message(report)
        _write(record)


def pytest_sessionfinish(session, exitstatus):
    if not hasattr(session.config, "workerinput"):
        _append(json.dumps({"kind": "finish"}) + "\n")


def _new_record(test_id):
    return {
        "kind": "test",
        "test_id": test_id,
        "outcome": "passed",
        "duration_s": 0.0,
        "exception_type": "",
        "message": "",
        "top_frame": "",
    }


def _add_phase(record, report, excinfo):
    if record["outcome"] in ("failed", "error"):
        return
    if report.failed:
        record["outcome"] = "failed" if report.when == "call" else "error"
        record.update(_error_details(report, excinfo))
    elif report.skipped:
        record["outcome"] = "skipped"
        record["message"] = _skip_message(report)


def _error_details(report, excinfo):
    if excinfo is None:
        return {"message": _first_line(_text(report.longrepr))}
    excinfo = _real_error(excinfo)
    return {
        "exception_type": excinfo.type.__name__,
        "message": _first_line(_text(excinfo.value)),
        "top_frame": _top_frame(excinfo),
    }


def _real_error(excinfo):
    cause = getattr(excinfo.value, "__cause__", None)
    if isinstance(excinfo.value, pytest.Collector.CollectError) and cause is not None:
        return pytest.ExceptionInfo.from_exc_info((type(cause), cause, cause.__traceback__))
    return excinfo


def _top_frame(excinfo):
    for entry in reversed(list(excinfo.traceback)):
        path = _project_path(str(entry.path))
        if path:
            return path + ":" + str(entry.name)
    return ""


def _project_path(path):
    if not os.path.isabs(path):
        return ""
    real = os.path.realpath(path)
    prefix = _state["root"] + os.sep
    if not real.startswith(prefix):
        return ""
    return real[len(prefix):].replace(os.sep, "/")


def _skip_message(report):
    if hasattr(report, "wasxfail"):
        reason = _first_line(_text(report.wasxfail))
        return "xfail: " + reason if reason else "xfail"
    longrepr = report.longrepr
    if isinstance(longrepr, tuple) and len(longrepr) == 3:
        reason = _text(longrepr[2])
        if reason.startswith("Skipped: "):
            reason = reason[len("Skipped: "):]
        return _first_line(reason)
    return ""


def _text(value):
    try:
        return str(value)
    except Exception:
        return ""


def _first_line(text):
    lines = text.strip().splitlines()
    return lines[0][:_MAX_MESSAGE] if lines else ""


def _write(record):
    _append(json.dumps(record) + "\n")


def _append(text):
    if not _report_file:
        return
    with open(_report_file, "a", encoding="utf-8") as handle:
        handle.write(text)
"""


def _remove_old_file(path: Path) -> None:
    path.unlink(missing_ok=True)


def _normal_file_size(path: Path) -> int | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return info.st_size if stat.S_ISREG(info.st_mode) else None


def _write_plugin(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f'{PLUGIN_MODULE}.py'
    _remove_old_file(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write(_PLUGIN_SOURCE)


def _run_pytest(
    runner: CommandRunner,
    project_dir: Path,
    out_dir: Path,
    config: TestsConfig,
    results_file: Path,
    junit_file: Path,
    extra_args: list[str],
) -> CommandResult:
    _write_plugin(out_dir)
    _remove_old_file(results_file)
    _remove_old_file(junit_file)
    argv = [
        *(config.command or DEFAULT_COMMAND),
        '-p',
        PLUGIN_MODULE,
        '-p',
        'no:cacheprovider',
        f'--rootdir={project_dir}',
        f'--junitxml={junit_file}',
        *extra_args,
    ]
    env = {
        'PYTHONPATH': str(out_dir),
        REPORT_ENV: str(results_file),
        'COVERAGE_FILE': str(out_dir / COVERAGE_DATA_FILE),
        'PYTHONDONTWRITEBYTECODE': '1',
    }
    return runner.run(argv, cwd=project_dir, writable_dirs=[out_dir], timeout_s=config.timeout_s, env=env)


def _coverage_args(coverage_xml: Path) -> list[str]:
    return ['--cov=.', f'--cov-report=xml:{coverage_xml}']


@dataclass(frozen=True)
class _ResultFile:
    results: list[TestResult]
    finished: bool
    bad_lines: int


@dataclass(frozen=True)
class _RunData:
    results: list[TestResult]
    reasons: list[str]
    complete: bool


def _is_safe_test_id(test_id: str) -> bool:
    return 0 < len(test_id) <= _MAX_TEST_ID and test_id.isprintable() and not test_id.startswith('-')


def _clean(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ''
    return ''.join(ch if ch.isprintable() else ' ' for ch in value[:limit]).strip()


def _duration(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    try:
        seconds = float(value)
    except OverflowError:
        return 0.0
    return seconds if math.isfinite(seconds) and seconds >= 0 else 0.0


def _parse_line(line: str) -> dict[str, object] | None:
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def _to_result(record: dict[str, object]) -> TestResult | None:
    test_id = record.get('test_id')
    outcome = record.get('outcome')
    if record.get('kind') != 'test' or not isinstance(test_id, str) or not _is_safe_test_id(test_id):
        return None
    if not isinstance(outcome, str) or outcome not in _OUTCOMES:
        return None
    return TestResult(
        test_id=test_id,
        outcome=_OUTCOMES[outcome],
        duration_s=_duration(record.get('duration_s')),
        message=_clean(record.get('message'), _MAX_MESSAGE),
        exception_type=_clean(record.get('exception_type'), _MAX_EXCEPTION_TYPE),
        top_frame=_clean(record.get('top_frame'), _MAX_TOP_FRAME),
    )


def _read_result_file(path: Path) -> _ResultFile:
    by_id: dict[str, TestResult] = {}
    finished = False
    bad_lines = 0
    with path.open('r', encoding='utf-8', errors='replace') as handle:
        for line in handle:
            if not line.strip():
                continue
            record = _parse_line(line)
            if record is not None and record.get('kind') == 'finish':
                finished = True
                continue
            result = _to_result(record) if record is not None else None
            if result is None:
                bad_lines += 1
            else:
                by_id[result.test_id] = result
    return _ResultFile(results=list(by_id.values()), finished=finished, bad_lines=bad_lines)


def _no_results(reason: str) -> _RunData:
    return _RunData(results=[], reasons=[reason], complete=False)


def _read_run(command: CommandResult, results_file: Path, config: TestsConfig) -> _RunData:
    code = command.exit_code
    if code == EXIT_NOT_FOUND:
        program = (config.command or DEFAULT_COMMAND)[0]
        return _no_results(f'The test program "{program}" was not found.')
    if command.timed_out or code == EXIT_TIMEOUT:
        return _no_results(
            f'The tests ran longer than the time limit of {config.timeout_s} seconds and were stopped.'
        )
    size = _normal_file_size(results_file)
    if size is None:
        if code == PYTEST_USAGE_ERROR:
            return _no_results(_EXIT_REASONS[PYTEST_USAGE_ERROR])
        return _no_results(
            f'The test command wrote no result file (exit code {code}), so there are no results.'
        )
    if size > _MAX_RESULT_BYTES:
        return _no_results('The pytest result file is too large, so it was not read.')
    data = _read_result_file(results_file)
    if not data.finished:
        return _no_results(
            f'The test run stopped before the end (exit code {code}). Its results were not kept.'
        )
    reasons: list[str] = []
    if code in _EXIT_REASONS:
        reasons.append(_EXIT_REASONS[code])
    elif code not in _COMPLETE_EXIT_CODES:
        reasons.append(f'The test command ended with exit code {code}. Some tests may not have run.')
    if data.bad_lines:
        reasons.append(f'Lines of the pytest result file that could not be read: {data.bad_lines}.')
    return _RunData(results=data.results, reasons=reasons, complete=code != PYTEST_USAGE_ERROR)


def _read_coverage(
    run: _RunData, with_coverage: bool, coverage_xml: Path, project_dir: Path
) -> tuple[list[CoverageFile], str]:
    if not run.complete:
        return [], 'The test run was not complete, so coverage was not measured.'
    if not with_coverage:
        return [], (
            'pytest did not accept the coverage options. pytest-cov is not installed '
            'or is switched off, so coverage was not measured.'
        )
    if _normal_file_size(coverage_xml) is None:
        return [], 'The test run wrote no coverage file.'
    try:
        return parse_coverage_xml(coverage_xml, project_dir), ''
    except ValueError as exc:
        return [], f'The coverage file could not be used. {exc}'


def _pick_result(test_id: str, run: _RunData) -> TestResult:
    for result in run.results:
        if result.test_id == test_id:
            return result
    if any(result.test_id.startswith(f'{test_id}::') for result in run.results):
        return TestResult(
            test_id=test_id, outcome=TestOutcome.PASSED, message='No collection error this time.'
        )
    reason = run.reasons[0] if run.reasons else 'pytest wrote no result for this test.'
    return TestResult(test_id=test_id, outcome=TestOutcome.ERROR, message=reason)


def _rerun_one(
    runner: CommandRunner, project_dir: Path, out_dir: Path, config: TestsConfig, number: int, test_id: str
) -> TestResult:
    if not _is_safe_test_id(test_id):
        return TestResult(
            test_id=test_id,
            outcome=TestOutcome.ERROR,
            message='This test ID is not valid, so the test was not run.',
        )
    results_file = out_dir / f'pytest-rerun-{number:04d}.jsonl'
    junit_file = out_dir / f'junit-rerun-{number:04d}.xml'
    command = _run_pytest(runner, project_dir, out_dir, config, results_file, junit_file, ['--', test_id])
    return _pick_result(test_id, _read_run(command, results_file, config))


def _read_small_text(path: Path) -> str | None:
    size = _normal_file_size(path)
    if size is None or size > _MAX_CONFIG_BYTES:
        return None
    try:
        return path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return None


def _pyproject_has_pytest(path: Path) -> bool:
    text = _read_small_text(path)
    if text is None:
        return False
    try:
        tool = tomllib.loads(text).get('tool')
    except (tomllib.TOMLDecodeError, RecursionError):
        return False
    return isinstance(tool, dict) and 'pytest' in tool


def _ini_has_section(path: Path, section: str) -> bool:
    text = _read_small_text(path)
    if text is None:
        return False
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(text)
    except configparser.Error:
        return False
    return parser.has_section(section)


def _has_pytest_config(project_dir: Path) -> bool:
    return (
        _normal_file_size(project_dir / 'pytest.ini') is not None
        or _pyproject_has_pytest(project_dir / 'pyproject.toml')
        or _ini_has_section(project_dir / 'setup.cfg', 'tool:pytest')
        or _ini_has_section(project_dir / 'tox.ini', 'pytest')
    )


def _is_test_file_name(name: str) -> bool:
    return name.endswith('.py') and (name.startswith('test_') or name.endswith('_test.py'))


def _has_test_files(project_dir: Path) -> bool:
    if (project_dir / 'tests').is_dir():
        return True
    for _folder, dirs, files in os.walk(project_dir):
        dirs[:] = [d for d in dirs if not d.startswith('.') and d not in _SKIP_DIRS]
        if any(_is_test_file_name(name) for name in files):
            return True
    return False


class PytestAdapter:
    name = 'python'

    def detect(self, project_dir: Path) -> bool:
        return _has_pytest_config(project_dir) or _has_test_files(project_dir)

    def run_tests(
        self,
        project_dir: Path,
        runner: CommandRunner,
        out_dir: Path,
        config: TestsConfig,
    ) -> TestRunOutput:
        project_dir, out_dir = project_dir.resolve(), out_dir.resolve()
        results_file = out_dir / RESULTS_FILE
        junit_file = out_dir / JUNIT_FILE
        coverage_xml = out_dir / COVERAGE_XML_FILE
        _remove_old_file(coverage_xml)

        with_coverage = True
        command = _run_pytest(
            runner, project_dir, out_dir, config, results_file, junit_file, _coverage_args(coverage_xml)
        )
        if command.exit_code == PYTEST_USAGE_ERROR:
            with_coverage = False
            command = _run_pytest(runner, project_dir, out_dir, config, results_file, junit_file, [])

        run = _read_run(command, results_file, config)
        coverage, coverage_reason = _read_coverage(run, with_coverage, coverage_xml, project_dir)
        not_tested = [NotTested(area='tests', reason=reason) for reason in run.reasons]
        if coverage_reason:
            not_tested.append(NotTested(area='coverage', reason=coverage_reason))
        return TestRunOutput(results=run.results, coverage=coverage, not_tested=not_tested, command=command)

    def rerun(
        self,
        project_dir: Path,
        runner: CommandRunner,
        out_dir: Path,
        test_ids: list[str],
        config: TestsConfig,
    ) -> list[TestResult]:
        project_dir, out_dir = project_dir.resolve(), out_dir.resolve()
        return [
            _rerun_one(runner, project_dir, out_dir, config, number, test_id)
            for number, test_id in enumerate(test_ids, start=1)
        ]
