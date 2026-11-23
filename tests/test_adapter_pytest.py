"""Tests for the pytest adapter.

Most tests run REAL pytest (the one in this virtual environment) on a small
project in a temp folder, through ``LocalRunner``. Nothing is mocked there.

``ScriptedRunner`` stands in for the sandbox in the tests about hostile
output: it starts nothing and leaves the given files in ``out_dir``, like
code in the sandbox could.
"""

from __future__ import annotations

import ast
import json
import sys
import textwrap
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from qa.adapters import available_adapters, get_adapter, python_pytest
from qa.adapters.base import LanguageAdapter, TestRunOutput
from qa.adapters.python_pytest import (
    COVERAGE_XML_FILE,
    JUNIT_FILE,
    PLUGIN_MODULE,
    RESULTS_FILE,
    PytestAdapter,
)
from qa.models import CoverageFile, NotTested, SandboxLevel, TestOutcome, TestResult, TestsConfig
from qa.runner import EXIT_NOT_FOUND, EXIT_TIMEOUT, CommandResult
from tests.helpers import LocalRunner

PYTEST = [sys.executable, "-m", "pytest"]
NO_SUCH_PROGRAM = "qa-test-program-that-does-not-exist"
BASIC = "tests/test_basic.py"


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))


def _snapshot(folder: Path) -> dict[str, bytes | None]:
    """Every file and folder under ``folder``, with the file content."""
    return {
        str(path.relative_to(folder)): path.read_bytes() if path.is_file() else None
        for path in sorted(folder.rglob("*"))
    }


def _by_id(results: list[TestResult]) -> dict[str, TestResult]:
    assert len({r.test_id for r in results}) == len(results), "a test ID is in the results twice"
    return {r.test_id: r for r in results}


def _without_duration(results: list[TestResult]) -> dict[str, TestResult]:
    return {r.test_id: r.model_copy(update={"duration_s": 0.0}) for r in results}


def _reasons(not_tested: list[NotTested], area: str) -> list[str]:
    return [item.reason for item in not_tested if item.area == area]


def _make_project(folder: Path, files: dict[str, str]) -> Path:
    # The empty pytest.ini stops pytest from looking for a config file in a parent folder.
    _write(folder / "pytest.ini", "[pytest]\n")
    for name, text in files.items():
        _write(folder / name, text)
    return folder


CALC = """
    import json


    def add(a, b):
        return a + b


    def parse(text):
        return json.loads(text)


    def check_positive(n):
        assert n > 0, "n must be positive"
        return n


    def never_called():
        return 42
"""

TEST_BASIC = """
    import time

    import pytest

    from calc import add, check_positive, parse


    def test_passes():
        time.sleep(0.05)
        assert add(1, 2) == 3


    def test_fails_in_project_code():
        check_positive(-1)


    def test_fails_inside_a_library():
        parse("{")


    @pytest.fixture
    def broken():
        raise RuntimeError("fixture is broken")


    def test_fixture_error(broken):
        pass


    @pytest.fixture
    def bad_cleanup():
        yield 1
        raise OSError("cleanup went wrong")


    def test_teardown_error(bad_cleanup):
        assert bad_cleanup == 1


    @pytest.mark.skip(reason="not ready")
    def test_skipped():
        pass


    @pytest.mark.xfail(reason="known bug")
    def test_expected_failure():
        assert add(1, 1) == 3


    @pytest.mark.parametrize("value", [1, 2])
    def test_param(value):
        assert value == 1


    class TestGroup:
        def test_in_class(self):
            assert True


    def test_long_message():
        raise ValueError("first line " + "x" * 1000)


    def test_two_line_message():
        raise ValueError("line one\\nline two")


    def test_body_and_cleanup_fail(bad_cleanup):
        assert add(1, 1) == 3
"""

TEST_UNITTEST = """
    import unittest


    class NumbersCase(unittest.TestCase):
        def test_numbers(self):
            self.assertEqual(1, 2)
"""

TEST_NEEDS_LIB = """
    import pytest

    pytest.importorskip("a_module_that_is_not_installed")


    def test_never_collected():
        pass
"""


@dataclass
class SuiteRun:
    project: Path
    out: Path
    before: dict[str, bytes | None]  # the project folder before the run
    runner: LocalRunner
    output: TestRunOutput


@pytest.fixture(scope="module")
def suite(tmp_path_factory: pytest.TempPathFactory) -> SuiteRun:
    """One real pytest run over a project with every kind of test."""
    base = tmp_path_factory.mktemp("suite")
    project = _make_project(
        base / "project",
        {
            "calc.py": CALC,
            BASIC: TEST_BASIC,
            "tests/test_needs_lib.py": TEST_NEEDS_LIB,
            "tests/test_unit.py": TEST_UNITTEST,
        },
    )
    before = _snapshot(project)
    runner = LocalRunner()
    output = PytestAdapter().run_tests(project, runner, base / "out", TestsConfig(command=PYTEST))
    return SuiteRun(project=project, out=base / "out", before=before, runner=runner, output=output)


class ScriptedRunner:
    """Starts nothing. Leaves the given files in out_dir and returns the given exit codes."""

    level = SandboxLevel.NONE

    def __init__(self, files: dict[str, str] | None = None, exit_codes: Sequence[int] = (0,)) -> None:
        self.files = files or {}
        self.exit_codes = list(exit_codes)
        self.calls: list[dict[str, Any]] = []

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        writable_dirs: Sequence[Path] = (),
        readonly_dirs: Sequence[Path] = (),
        timeout_s: int = 600,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        self.calls.append(
            {
                "argv": list(argv),
                "cwd": cwd,
                "writable_dirs": list(writable_dirs),
                "timeout_s": timeout_s,
                "env": dict(env or {}),
            }
        )
        for name, text in self.files.items():
            (Path(writable_dirs[0]) / name).write_text(text)
        code = self.exit_codes[min(len(self.calls), len(self.exit_codes)) - 1]
        return CommandResult(argv=list(argv), exit_code=code, timed_out=code == EXIT_TIMEOUT)

    def describe(self) -> str:
        return "sandbox: none (scripted test runner)"


def _line(test_id: str, outcome: str = "passed", **more: object) -> str:
    return json.dumps({"kind": "test", "test_id": test_id, "outcome": outcome, **more}) + "\n"


FINISH = json.dumps({"kind": "finish"}) + "\n"


# --------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------


def test_registry_knows_the_python_adapter() -> None:
    adapter = get_adapter("python")

    assert available_adapters() == ["python"]
    assert isinstance(adapter, PytestAdapter)
    assert isinstance(adapter, LanguageAdapter)
    assert adapter.name == "python"


def test_registry_gives_a_new_adapter_each_time() -> None:
    assert get_adapter("python") is not get_adapter("python")


def test_registry_unknown_name_lists_the_known_names() -> None:
    with pytest.raises(KeyError) as caught:
        get_adapter("cobol")

    message = caught.value.args[0]
    assert '"cobol"' in message
    assert "python" in message


# --------------------------------------------------------------------------
# detect()
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("pyproject.toml", '[tool.pytest.ini_options]\naddopts = "-q"\n'),
        ("pytest.ini", "[pytest]\n"),
        ("setup.cfg", "[tool:pytest]\naddopts = -q\n"),
        ("tox.ini", "[tox]\nenvlist = py312\n\n[pytest]\naddopts = -q\n"),
        ("tests/data.txt", "a tests folder is enough\n"),
        ("test_top.py", "def test_a():\n    pass\n"),
        ("src/pkg/deep/test_deep.py", "def test_a():\n    pass\n"),
        ("src/pkg/thing_test.py", "def test_a():\n    pass\n"),
    ],
)
def test_detect_sees_pytest_signs(tmp_path: Path, name: str, text: str) -> None:
    _write(tmp_path / name, text)

    assert PytestAdapter().detect(tmp_path) is True


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("README.md", "# nothing to test\n"),
        ("pyproject.toml", '[project]\nname = "x"\n\n[tool.ruff]\nline-length = 100\n'),
        ("pyproject.toml", "[tool.pytest.ini_options\nthis is not TOML"),
        ("setup.cfg", "[metadata]\nname = x\n"),
        ("setup.cfg", "no section header at all\n"),
        ("tox.ini", "[tox]\nenvlist = py312\n"),
        ("app/main.py", "print('hello')\n"),
        ("app/testing.py", "def helper():\n    pass\n"),
        ("node_modules/lib/test_lib.py", "def test_a():\n    pass\n"),
        (".venv/lib/site-packages/pkg/test_pkg.py", "def test_a():\n    pass\n"),
    ],
)
def test_detect_says_no_without_pytest_signs(tmp_path: Path, name: str, text: str) -> None:
    _write(tmp_path / name, text)

    assert PytestAdapter().detect(tmp_path) is False


def test_detect_says_no_for_a_missing_folder(tmp_path: Path) -> None:
    assert PytestAdapter().detect(tmp_path / "not-here") is False


# --------------------------------------------------------------------------
# run_tests(): real pytest
# --------------------------------------------------------------------------


def test_every_test_has_exactly_one_result(suite: SuiteRun) -> None:
    assert sorted(_by_id(suite.output.results)) == sorted(
        [
            f"{BASIC}::test_passes",
            f"{BASIC}::test_fails_in_project_code",
            f"{BASIC}::test_fails_inside_a_library",
            f"{BASIC}::test_fixture_error",
            f"{BASIC}::test_teardown_error",
            f"{BASIC}::test_skipped",
            f"{BASIC}::test_expected_failure",
            f"{BASIC}::test_param[1]",
            f"{BASIC}::test_param[2]",
            f"{BASIC}::TestGroup::test_in_class",
            f"{BASIC}::test_long_message",
            f"{BASIC}::test_two_line_message",
            f"{BASIC}::test_body_and_cleanup_fail",
            "tests/test_needs_lib.py",
            "tests/test_unit.py::NumbersCase::test_numbers",
        ]
    )


def test_passing_test(suite: SuiteRun) -> None:
    result = _by_id(suite.output.results)[f"{BASIC}::test_passes"]

    assert result.outcome is TestOutcome.PASSED
    assert (result.message, result.exception_type, result.top_frame) == ("", "", "")
    assert 0.04 <= result.duration_s < 5  # the test sleeps for 0.05 seconds


def test_failing_test_names_the_project_function_that_raised(suite: SuiteRun) -> None:
    result = _by_id(suite.output.results)[f"{BASIC}::test_fails_in_project_code"]

    assert result.outcome is TestOutcome.FAILED
    assert result.exception_type == "AssertionError"
    assert result.message == "n must be positive"
    # The deepest frame inside the project, with no line number.
    assert result.top_frame == "calc.py:check_positive"


def test_top_frame_is_the_deepest_frame_inside_the_project_not_inside_a_library(suite: SuiteRun) -> None:
    # The error is raised inside the json module. The last project function
    # on the way there is calc.parse.
    result = _by_id(suite.output.results)[f"{BASIC}::test_fails_inside_a_library"]

    assert result.outcome is TestOutcome.FAILED
    assert result.exception_type == "JSONDecodeError"
    assert result.top_frame == "calc.py:parse"


def test_unittest_style_test(suite: SuiteRun) -> None:
    result = _by_id(suite.output.results)["tests/test_unit.py::NumbersCase::test_numbers"]

    assert result.outcome is TestOutcome.FAILED
    assert result.exception_type == "AssertionError"
    assert result.message == "1 != 2"
    assert result.top_frame == "tests/test_unit.py:test_numbers"


def test_error_in_a_fixture_is_an_error_not_a_failure(suite: SuiteRun) -> None:
    result = _by_id(suite.output.results)[f"{BASIC}::test_fixture_error"]

    assert result.outcome is TestOutcome.ERROR
    assert result.exception_type == "RuntimeError"
    assert result.message == "fixture is broken"
    assert result.top_frame == f"{BASIC}:broken"


def test_error_in_teardown_is_an_error_even_if_the_test_body_passed(suite: SuiteRun) -> None:
    result = _by_id(suite.output.results)[f"{BASIC}::test_teardown_error"]

    assert result.outcome is TestOutcome.ERROR
    assert result.exception_type == "OSError"
    assert result.top_frame == f"{BASIC}:bad_cleanup"


def test_skipped_test_keeps_the_reason(suite: SuiteRun) -> None:
    result = _by_id(suite.output.results)[f"{BASIC}::test_skipped"]

    assert result.outcome is TestOutcome.SKIPPED
    assert result.message == "not ready"
    assert result.exception_type == ""


def test_expected_failure_is_not_reported_as_a_failure(suite: SuiteRun) -> None:
    result = _by_id(suite.output.results)[f"{BASIC}::test_expected_failure"]

    assert result.outcome is TestOutcome.SKIPPED
    assert result.message == "xfail: known bug"
    assert result.exception_type == ""


def test_parametrized_test_has_one_result_per_value(suite: SuiteRun) -> None:
    results = _by_id(suite.output.results)

    assert results[f"{BASIC}::test_param[1]"].outcome is TestOutcome.PASSED
    failed = results[f"{BASIC}::test_param[2]"]
    assert failed.outcome is TestOutcome.FAILED
    assert failed.exception_type == "AssertionError"
    assert failed.top_frame == f"{BASIC}:test_param"


def test_test_inside_a_class(suite: SuiteRun) -> None:
    result = _by_id(suite.output.results)[f"{BASIC}::TestGroup::test_in_class"]

    assert result.outcome is TestOutcome.PASSED


def test_long_message_is_cut(suite: SuiteRun) -> None:
    result = _by_id(suite.output.results)[f"{BASIC}::test_long_message"]

    assert result.exception_type == "ValueError"
    assert result.message == "first line " + "x" * 289  # 300 characters


def test_message_is_only_the_first_line(suite: SuiteRun) -> None:
    result = _by_id(suite.output.results)[f"{BASIC}::test_two_line_message"]

    assert result.message == "line one"


def test_first_problem_of_a_test_is_kept(suite: SuiteRun) -> None:
    # The test body fails, and then the cleanup of its fixture fails too.
    result = _by_id(suite.output.results)[f"{BASIC}::test_body_and_cleanup_fail"]

    assert result.outcome is TestOutcome.FAILED
    assert result.exception_type == "AssertionError"
    assert result.top_frame == f"{BASIC}:test_body_and_cleanup_fail"


def test_file_skipped_as_a_whole_is_one_skipped_result(suite: SuiteRun) -> None:
    result = _by_id(suite.output.results)["tests/test_needs_lib.py"]

    assert result.outcome is TestOutcome.SKIPPED
    assert "a_module_that_is_not_installed" in result.message


def test_coverage_is_measured_per_project_file(suite: SuiteRun) -> None:
    coverage = {c.path: c for c in suite.output.coverage}

    # calc.py has 10 lines that can run. Two of them never run: the "return"
    # after the failed assert in check_positive, and the body of never_called.
    assert coverage["calc.py"] == CoverageFile(path="calc.py", lines_valid=10, lines_covered=8)
    assert BASIC in coverage
    assert all(not Path(path).is_absolute() and "\\" not in path for path in coverage)


def test_complete_run_has_no_not_tested_entries(suite: SuiteRun) -> None:
    assert suite.output.not_tested == []
    assert suite.output.command is not None
    assert suite.output.command.exit_code == 1  # pytest: some tests failed
    assert len(suite.runner.calls) == 1


def test_junit_file_is_kept_in_out_dir(suite: SuiteRun) -> None:
    junit = (suite.out / JUNIT_FILE).read_text()

    assert "<testsuite" in junit
    assert "test_fails_in_project_code" in junit


def test_nothing_is_written_into_the_project_folder(suite: SuiteRun) -> None:
    # No .pytest_cache, no __pycache__, no .coverage, no report files.
    assert _snapshot(suite.project) == suite.before


def test_plugin_file_uses_only_the_standard_library_and_pytest(suite: SuiteRun) -> None:
    # The plugin runs inside the project's own Python, where qa is not installed.
    tree = ast.parse((suite.out / f"{PLUGIN_MODULE}.py").read_text())
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])

    assert imported
    assert imported <= set(sys.stdlib_module_names) | {"pytest"}


def test_default_command_is_python_m_pytest(tmp_path: Path) -> None:
    runner = ScriptedRunner()

    PytestAdapter().run_tests(tmp_path / "project", runner, tmp_path / "out", TestsConfig())

    assert runner.calls[0]["argv"][:3] == ["python", "-m", "pytest"]


def test_command_goes_through_the_runner_with_the_contract_arguments(tmp_path: Path) -> None:
    project = _make_project(tmp_path / "project", {})
    out = tmp_path / "out"
    runner = ScriptedRunner()

    PytestAdapter().run_tests(project, runner, out, TestsConfig(command=["my-pytest", "--fast"], timeout_s=77))

    call = runner.calls[0]
    assert call["argv"][:2] == ["my-pytest", "--fast"]  # config.command replaces the default
    assert call["cwd"] == project.resolve()
    assert call["writable_dirs"] == [out.resolve()]
    assert call["timeout_s"] == 77
    assert call["env"]["PYTHONPATH"] == str(out.resolve())
    for value in call["env"].values():
        # Every path in the environment is inside out_dir, never inside the project.
        assert not Path(value).is_absolute() or Path(value).is_relative_to(out.resolve())


# --------------------------------------------------------------------------
# run_tests(): things that go wrong
# --------------------------------------------------------------------------


def test_collection_error_is_an_error_result_with_the_file_as_id(tmp_path: Path) -> None:
    project = _make_project(
        tmp_path / "project",
        {
            "tests/test_good.py": "def test_ok():\n    pass\n",
            "tests/test_broken.py": "import a_module_that_does_not_exist\n\n\ndef test_x():\n    pass\n",
        },
    )

    output = PytestAdapter().run_tests(project, LocalRunner(), tmp_path / "out", TestsConfig(command=PYTEST))

    results = _by_id(output.results)
    broken = results["tests/test_broken.py"]
    assert broken.outcome is TestOutcome.ERROR
    assert broken.exception_type == "ModuleNotFoundError"
    assert "a_module_that_does_not_exist" in broken.message
    assert broken.top_frame == "tests/test_broken.py:<module>"
    # pytest stops after a collection error. The good test did not run, and
    # the report must say that, not show it as passed.
    assert "tests/test_good.py::test_ok" not in results
    assert any("exit code 2" in reason for reason in _reasons(output.not_tested, "tests"))


def test_syntax_error_in_a_test_file_is_a_collection_error(tmp_path: Path) -> None:
    project = _make_project(tmp_path / "project", {"tests/test_syntax.py": "def test_y(:\n    pass\n"})

    output = PytestAdapter().run_tests(project, LocalRunner(), tmp_path / "out", TestsConfig(command=PYTEST))

    result = _by_id(output.results)["tests/test_syntax.py"]
    assert result.outcome is TestOutcome.ERROR
    assert result.exception_type == "SyntaxError"


def test_missing_pytest_cov_runs_again_without_coverage(suite: SuiteRun, tmp_path: Path) -> None:
    # "-p no:cov" switches the pytest-cov plugin off. pytest then does not
    # know "--cov", the same as when pytest-cov is not installed.
    runner = LocalRunner()
    config = TestsConfig(command=[*PYTEST, "-p", "no:cov"])

    output = PytestAdapter().run_tests(suite.project, runner, tmp_path / "out", config)

    # The same results as the run with coverage. Only the durations may differ.
    assert _without_duration(output.results) == _without_duration(suite.output.results)
    assert output.coverage == []
    assert len(_reasons(output.not_tested, "coverage")) == 1
    assert "pytest-cov" in _reasons(output.not_tested, "coverage")[0]
    assert _reasons(output.not_tested, "tests") == []
    assert len(runner.calls) == 2
    assert any(arg.startswith("--cov") for arg in runner.calls[0])
    assert not any(arg.startswith("--cov") for arg in runner.calls[1])
    assert output.command is not None and output.command.exit_code == 1
    assert _snapshot(suite.project) == suite.before


def test_missing_program_gives_not_tested_and_no_results(suite: SuiteRun, tmp_path: Path) -> None:
    config = TestsConfig(command=[NO_SUCH_PROGRAM])

    output = PytestAdapter().run_tests(suite.project, LocalRunner(), tmp_path / "out", config)

    assert output.results == []
    assert output.coverage == []
    assert output.command is not None and output.command.exit_code == EXIT_NOT_FOUND
    assert _reasons(output.not_tested, "tests") == [f'The test program "{NO_SUCH_PROGRAM}" was not found.']
    assert len(_reasons(output.not_tested, "coverage")) == 1


def test_timeout_gives_not_tested_and_no_results(tmp_path: Path) -> None:
    project = _make_project(
        tmp_path / "project",
        {"tests/test_slow.py": "import time\n\n\ndef test_sleeps():\n    time.sleep(120)\n"},
    )
    runner = LocalRunner()

    output = PytestAdapter().run_tests(project, runner, tmp_path / "out", TestsConfig(command=PYTEST, timeout_s=1))

    assert output.results == []
    assert output.coverage == []
    assert output.command is not None and output.command.timed_out
    assert output.command.exit_code == EXIT_TIMEOUT
    reasons = _reasons(output.not_tested, "tests")
    assert len(reasons) == 1 and "time limit of 1 seconds" in reasons[0]
    assert len(runner.calls) == 1  # a run that timed out is not started again


def test_run_that_dies_in_the_middle_gives_no_results(tmp_path: Path) -> None:
    # The process ends itself with exit code 1. That code looks like "some
    # tests failed", but pytest never reached its end.
    project = _make_project(
        tmp_path / "project",
        {
            "tests/test_dies.py": """
                import os


                def test_a_passes():
                    pass


                def test_b_ends_the_process():
                    os._exit(1)


                def test_c_never_runs():
                    pass
            """
        },
    )
    out = tmp_path / "out"

    output = PytestAdapter().run_tests(project, LocalRunner(), out, TestsConfig(command=PYTEST))

    assert "test_a_passes" in (out / RESULTS_FILE).read_text()  # the plugin did write a line
    assert output.results == []
    assert output.command is not None and output.command.exit_code == 1
    reasons = _reasons(output.not_tested, "tests")
    assert len(reasons) == 1 and "stopped before the end" in reasons[0]
    assert len(_reasons(output.not_tested, "coverage")) == 1


def test_project_without_tests_says_so(tmp_path: Path) -> None:
    project = _make_project(tmp_path / "project", {"app.py": "VALUE = 1\n"})

    output = PytestAdapter().run_tests(project, LocalRunner(), tmp_path / "out", TestsConfig(command=PYTEST))

    assert output.results == []
    assert output.command is not None and output.command.exit_code == 5
    assert any("no tests" in reason for reason in _reasons(output.not_tested, "tests"))


def test_usage_error_that_is_not_about_coverage_gives_not_tested(suite: SuiteRun, tmp_path: Path) -> None:
    runner = LocalRunner()
    config = TestsConfig(command=[*PYTEST, "--this-option-does-not-exist"])

    output = PytestAdapter().run_tests(suite.project, runner, tmp_path / "out", config)

    assert output.results == []
    assert output.command is not None and output.command.exit_code == 4
    assert any("exit code 4" in reason for reason in _reasons(output.not_tested, "tests"))
    # The coverage tool is not blamed: the run without coverage failed too.
    assert not any("pytest-cov" in reason for reason in _reasons(output.not_tested, "coverage"))
    assert len(_reasons(output.not_tested, "coverage")) == 1


def test_usage_error_after_pytest_started_does_not_blame_the_coverage_tool(suite: SuiteRun, tmp_path: Path) -> None:
    # pytest starts, loads the plugin, and then stops: the folder to test does not exist.
    runner = LocalRunner()
    config = TestsConfig(command=[*PYTEST, "a_folder_that_does_not_exist"])

    output = PytestAdapter().run_tests(suite.project, runner, tmp_path / "out", config)

    assert output.results == []
    assert output.command is not None and output.command.exit_code == 4
    assert (tmp_path / "out" / RESULTS_FILE).exists()  # this time there is a result file
    assert any("exit code 4" in reason for reason in _reasons(output.not_tested, "tests"))
    assert _reasons(output.not_tested, "coverage") == ["The test run was not complete, so coverage was not measured."]


def test_results_of_an_earlier_run_in_the_same_out_dir_are_not_read_again(suite: SuiteRun, tmp_path: Path) -> None:
    out = tmp_path / "out"
    adapter = PytestAdapter()
    first = adapter.run_tests(suite.project, LocalRunner(), out, TestsConfig(command=PYTEST))
    assert first.results and first.coverage

    second = adapter.run_tests(suite.project, LocalRunner(), out, TestsConfig(command=[NO_SUCH_PROGRAM]))

    assert second.results == []
    assert second.coverage == []
    assert not (out / RESULTS_FILE).exists()
    assert not (out / COVERAGE_XML_FILE).exists()
    assert not (out / JUNIT_FILE).exists()


# --------------------------------------------------------------------------
# run_tests(): the files in out_dir are untrusted
# --------------------------------------------------------------------------


def test_bad_lines_in_the_result_file_are_dropped_and_counted(tmp_path: Path) -> None:
    text = (
        _line("tests/test_a.py::test_good", "failed", message="boom", exception_type="KeyError", top_frame="a.py:f")
        + "this is not JSON\n"
        + '["a", "list"]\n'
        + _line("tests/test_a.py::test_strange", "exploded")
        + _line("tests/test_a.py::test_flaky", "flaky")
        + _line("--collect-only")
        + _line("tests/test_a.py::test_new\nline")
        + _line("")
        + json.dumps({"kind": "test", "test_id": 5, "outcome": "passed"})
        + "\n"
        + json.dumps({"kind": "test", "test_id": "tests/test_a.py::test_list", "outcome": ["passed"]})
        + "\n"
        + FINISH
    )
    runner = ScriptedRunner({RESULTS_FILE: text}, exit_codes=[1])

    output = PytestAdapter().run_tests(tmp_path / "project", runner, tmp_path / "out", TestsConfig())

    assert output.results == [
        TestResult(
            test_id="tests/test_a.py::test_good",
            outcome=TestOutcome.FAILED,
            message="boom",
            exception_type="KeyError",
            top_frame="a.py:f",
        )
    ]
    assert _reasons(output.not_tested, "tests") == ["Lines of the pytest result file that could not be read: 9."]


def test_text_from_the_result_file_is_cut_and_cleaned(tmp_path: Path) -> None:
    text = (
        _line(
            "tests/test_a.py::test_x",
            "failed",
            message="\x1b[31mred\x00alert\x1b[0m " + "m" * 5000,
            exception_type="E" * 5000,
            top_frame="f" * 5000,
            duration_s=float("nan"),
        )
        + _line("tests/test_a.py::test_y", duration_s=-3)
        + _line("tests/test_a.py::test_z", duration_s="12")
        + _line("tests/test_a.py::test_w", duration_s=1.5, message=["not", "text"])
        + FINISH
    )
    runner = ScriptedRunner({RESULTS_FILE: text})

    output = PytestAdapter().run_tests(tmp_path / "project", runner, tmp_path / "out", TestsConfig())

    results = _by_id(output.results)
    first = results["tests/test_a.py::test_x"]
    assert first.message.startswith("[31mred alert [0m mmm")  # no escape and no NUL character
    assert first.message.isprintable()
    assert len(first.message) <= 300
    assert len(first.exception_type) <= 200
    assert len(first.top_frame) <= 500
    assert [results[f"tests/test_a.py::test_{name}"].duration_s for name in "xyzw"] == [0.0, 0.0, 0.0, 1.5]
    assert results["tests/test_a.py::test_w"].message == ""


def test_same_test_id_twice_gives_one_result_and_the_last_line_wins(tmp_path: Path) -> None:
    text = (
        _line("tests/test_a.py::test_x", "failed")
        + _line("tests/test_b.py::test_y")
        + _line("tests/test_a.py::test_x")
        + FINISH
    )
    runner = ScriptedRunner({RESULTS_FILE: text})

    output = PytestAdapter().run_tests(tmp_path / "project", runner, tmp_path / "out", TestsConfig())

    assert [(r.test_id, r.outcome) for r in output.results] == [
        ("tests/test_a.py::test_x", TestOutcome.PASSED),
        ("tests/test_b.py::test_y", TestOutcome.PASSED),
    ]


def test_result_file_without_the_finish_line_gives_no_results(tmp_path: Path) -> None:
    runner = ScriptedRunner({RESULTS_FILE: _line("tests/test_a.py::test_x")}, exit_codes=[0])

    output = PytestAdapter().run_tests(tmp_path / "project", runner, tmp_path / "out", TestsConfig())

    assert output.results == []
    assert any("stopped before the end" in reason for reason in _reasons(output.not_tested, "tests"))


def test_result_file_that_is_too_large_is_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(python_pytest, "_MAX_RESULT_BYTES", 50)  # a small limit, so the test file can be small
    runner = ScriptedRunner({RESULTS_FILE: _line("tests/test_a.py::test_x") + FINISH})

    output = PytestAdapter().run_tests(tmp_path / "project", runner, tmp_path / "out", TestsConfig())

    assert output.results == []
    assert any("too large" in reason for reason in _reasons(output.not_tested, "tests"))


def test_no_result_file_gives_no_results(tmp_path: Path) -> None:
    runner = ScriptedRunner({}, exit_codes=[0])

    output = PytestAdapter().run_tests(tmp_path / "project", runner, tmp_path / "out", TestsConfig())

    assert output.results == []
    assert any("no result file" in reason for reason in _reasons(output.not_tested, "tests"))
    assert len(_reasons(output.not_tested, "coverage")) == 1


@pytest.mark.parametrize(
    ("exit_code", "words"),
    [(2, "stopped early"), (3, "internal error"), (5, "no tests"), (139, "exit code 139")],
)
def test_unusual_exit_code_keeps_the_results_but_adds_a_note(tmp_path: Path, exit_code: int, words: str) -> None:
    runner = ScriptedRunner({RESULTS_FILE: _line("tests/test_a.py::test_x") + FINISH}, exit_codes=[exit_code])

    output = PytestAdapter().run_tests(tmp_path / "project", runner, tmp_path / "out", TestsConfig())

    assert [r.test_id for r in output.results] == ["tests/test_a.py::test_x"]
    reasons = _reasons(output.not_tested, "tests")
    assert len(reasons) == 1 and words in reasons[0]


@pytest.mark.parametrize("exit_code", [0, 1, 6])
def test_exit_code_of_a_complete_run_adds_no_note(tmp_path: Path, exit_code: int) -> None:
    # 6 is new in pytest 9: all tests passed, but there were too many warnings.
    runner = ScriptedRunner({RESULTS_FILE: _line("tests/test_a.py::test_x") + FINISH}, exit_codes=[exit_code])

    output = PytestAdapter().run_tests(tmp_path / "project", runner, tmp_path / "out", TestsConfig())

    assert [r.test_id for r in output.results] == ["tests/test_a.py::test_x"]
    assert _reasons(output.not_tested, "tests") == []


def test_link_in_place_of_the_result_file_is_not_read(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    elsewhere = tmp_path / "elsewhere.jsonl"
    elsewhere.write_text(_line("tests/test_a.py::test_x") + FINISH)

    class LinkRunner(ScriptedRunner):
        def run(self, argv: Sequence[str], **kwargs: Any) -> CommandResult:
            (out / RESULTS_FILE).symlink_to(elsewhere)
            return super().run(argv, **kwargs)

    output = PytestAdapter().run_tests(tmp_path / "project", LinkRunner(), out, TestsConfig())

    assert output.results == []
    assert any("no result file" in reason for reason in _reasons(output.not_tested, "tests"))


def test_link_in_place_of_the_plugin_file_is_replaced_not_followed(tmp_path: Path) -> None:
    # A test run could leave a link in out_dir that points to a file of the
    # tool user. The next run must not write through it.
    out = tmp_path / "out"
    out.mkdir()
    victim = tmp_path / "important.txt"
    victim.write_text("keep me")
    plugin = out / f"{PLUGIN_MODULE}.py"
    plugin.symlink_to(victim)

    PytestAdapter().rerun(tmp_path / "project", ScriptedRunner(), out, ["tests/test_a.py::test_x"], TestsConfig())

    assert victim.read_text() == "keep me"
    assert not plugin.is_symlink()
    assert "pytest_runtest_makereport" in plugin.read_text()


def test_plugin_file_is_written_new_before_every_run(tmp_path: Path) -> None:
    # A test can change files in out_dir. The next run must not load a changed plugin.
    out = tmp_path / "out"
    plugin = out / f"{PLUGIN_MODULE}.py"
    seen: list[str] = []

    class ChangingRunner(ScriptedRunner):
        def run(self, argv: Sequence[str], **kwargs: Any) -> CommandResult:
            seen.append(plugin.read_text())
            plugin.write_text("raise SystemExit('changed by a test')\n")
            return super().run(argv, **kwargs)

    PytestAdapter().rerun(tmp_path / "project", ChangingRunner(), out, ["a.py::test_1", "a.py::test_2"], TestsConfig())

    assert len(seen) == 2
    assert seen[0] == seen[1]
    assert "pytest_runtest_makereport" in seen[1]


def test_coverage_file_with_a_doctype_is_not_used(tmp_path: Path) -> None:
    files = {
        RESULTS_FILE: _line("tests/test_a.py::test_x") + FINISH,
        COVERAGE_XML_FILE: '<?xml version="1.0"?><!DOCTYPE coverage [<!ENTITY a "b">]><coverage/>',
    }

    output = PytestAdapter().run_tests(tmp_path / "project", ScriptedRunner(files), tmp_path / "out", TestsConfig())

    assert [r.test_id for r in output.results] == ["tests/test_a.py::test_x"]
    assert output.coverage == []
    reasons = _reasons(output.not_tested, "coverage")
    assert len(reasons) == 1 and "DOCTYPE" in reasons[0]


def test_run_that_wrote_no_coverage_file_says_so(tmp_path: Path) -> None:
    runner = ScriptedRunner({RESULTS_FILE: _line("tests/test_a.py::test_x") + FINISH})

    output = PytestAdapter().run_tests(tmp_path / "project", runner, tmp_path / "out", TestsConfig())

    assert output.coverage == []
    assert _reasons(output.not_tested, "coverage") == ["The test run wrote no coverage file."]


# --------------------------------------------------------------------------
# rerun()
# --------------------------------------------------------------------------


def test_rerun_runs_exactly_the_given_test(suite: SuiteRun, tmp_path: Path) -> None:
    failing = f"{BASIC}::test_fails_in_project_code"
    out = tmp_path / "rerun"
    runner = LocalRunner()

    results = PytestAdapter().rerun(suite.project, runner, out, [failing], TestsConfig(command=PYTEST))

    assert len(results) == 1
    assert results[0].test_id == failing
    assert results[0].outcome is TestOutcome.FAILED
    assert results[0].exception_type == "AssertionError"
    assert results[0].top_frame == "calc.py:check_positive"
    assert len(runner.calls) == 1
    # Only that one test ran: the plugin wrote one test line and the finish line.
    lines = (out / "pytest-rerun-0001.jsonl").read_text().splitlines()
    assert [json.loads(line).get("test_id") for line in lines] == [failing, None]
    assert not (out / COVERAGE_XML_FILE).exists()  # no coverage in a rerun
    assert _snapshot(suite.project) == suite.before


def test_rerun_gives_one_result_per_id_in_the_same_order(suite: SuiteRun, tmp_path: Path) -> None:
    ids = [
        f"{BASIC}::test_param[2]",
        f"{BASIC}::TestGroup::test_in_class",
        f"{BASIC}::test_fixture_error",
        f"{BASIC}::test_that_does_not_exist",
    ]
    runner = LocalRunner()

    results = PytestAdapter().rerun(suite.project, runner, tmp_path / "rerun", ids, TestsConfig(command=PYTEST))

    assert [r.test_id for r in results] == ids
    assert [r.outcome for r in results] == [
        TestOutcome.FAILED,
        TestOutcome.PASSED,
        TestOutcome.ERROR,
        TestOutcome.ERROR,  # no result for an unknown test
    ]
    assert results[3].message != ""
    assert results[3].exception_type == ""
    assert len(runner.calls) == 4  # each test alone, in its own pytest run


def test_rerun_of_a_collection_error_gives_the_same_error(tmp_path: Path) -> None:
    project = _make_project(tmp_path / "project", {"tests/test_broken.py": "import a_module_that_does_not_exist\n"})

    results = PytestAdapter().rerun(
        project, LocalRunner(), tmp_path / "out", ["tests/test_broken.py"], TestsConfig(command=PYTEST)
    )

    assert [(r.test_id, r.outcome, r.exception_type) for r in results] == [
        ("tests/test_broken.py", TestOutcome.ERROR, "ModuleNotFoundError")
    ]


def test_rerun_of_a_collection_error_that_is_gone_is_not_an_error(tmp_path: Path) -> None:
    # The file could not be imported in the first run. Now it can. The rerun
    # must not say "error" again: that would look like the error was reproduced.
    project = _make_project(tmp_path / "project", {"tests/test_once_broken.py": "def test_ok():\n    pass\n"})

    results = PytestAdapter().rerun(
        project, LocalRunner(), tmp_path / "out", ["tests/test_once_broken.py"], TestsConfig(command=PYTEST)
    )

    assert [(r.test_id, r.outcome) for r in results] == [("tests/test_once_broken.py", TestOutcome.PASSED)]


@pytest.mark.parametrize("bad_id", ["", "--collect-only", "-x", "tests/test_a.py::test_x\n--pdb", "a\x00b", "x" * 5000])
def test_rerun_does_not_start_a_command_for_a_bad_test_id(tmp_path: Path, bad_id: str) -> None:
    runner = ScriptedRunner()

    results = PytestAdapter().rerun(tmp_path / "project", runner, tmp_path / "out", [bad_id], TestsConfig())

    assert runner.calls == []
    assert [(r.test_id, r.outcome) for r in results] == [(bad_id, TestOutcome.ERROR)]
    assert "not valid" in results[0].message


def test_rerun_passes_the_test_id_as_one_argument_after_the_options(tmp_path: Path) -> None:
    test_id = "tests/test_a.py::test_x[a b;c]"
    runner = ScriptedRunner()

    PytestAdapter().rerun(tmp_path / "project", runner, tmp_path / "out", [test_id], TestsConfig(timeout_s=55))

    call = runner.calls[0]
    assert call["argv"][-2:] == ["--", test_id]
    assert not any(arg.startswith("--cov") for arg in call["argv"])
    assert call["timeout_s"] == 55


def test_rerun_with_a_missing_program_is_an_error_result(suite: SuiteRun, tmp_path: Path) -> None:
    config = TestsConfig(command=[NO_SUCH_PROGRAM])
    test_id = f"{BASIC}::test_passes"

    results = PytestAdapter().rerun(suite.project, LocalRunner(), tmp_path / "out", [test_id], config)

    assert [(r.test_id, r.outcome) for r in results] == [(test_id, TestOutcome.ERROR)]
    assert "was not found" in results[0].message


def test_rerun_does_not_read_the_result_file_of_an_earlier_rerun(suite: SuiteRun, tmp_path: Path) -> None:
    out = tmp_path / "out"
    test_id = f"{BASIC}::test_passes"
    adapter = PytestAdapter()
    first = adapter.rerun(suite.project, LocalRunner(), out, [test_id], TestsConfig(command=PYTEST))
    assert first[0].outcome is TestOutcome.PASSED

    second = adapter.rerun(suite.project, ScriptedRunner(), out, [test_id], TestsConfig())

    assert second[0].outcome is TestOutcome.ERROR


def test_rerun_with_no_ids_starts_nothing(tmp_path: Path) -> None:
    runner = ScriptedRunner()

    assert PytestAdapter().rerun(tmp_path / "project", runner, tmp_path / "out", [], TestsConfig()) == []
    assert runner.calls == []
