"""Tests for the "qa" command."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from qa.cli import app
from qa.config import load_config
from tests.test_checkout import make_repo

MINI_TOML = """\
[project]
name = "mini"
[tests]
command = [{python}, "-m", "pytest"]
rerun_failed = 0
[scanners]
enabled = []
[sandbox]
backend = "none"
"""


@pytest.fixture(autouse=True)
def qa_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "qa-home"
    monkeypatch.setenv("QA_HOME", str(home))
    return home


def _qa(*args: str) -> tuple[int, str]:
    result = CliRunner().invoke(app, list(args))
    return result.exit_code, result.output


def _one_sentence(output: str) -> bool:
    return len(output.strip().splitlines()) == 1 and "Traceback" not in output


def test_init_writes_a_config_and_never_overwrites_it(tmp_path: Path) -> None:
    project = tmp_path / "shop"
    project.mkdir()

    code, output = _qa("init", str(project))

    assert code == 0
    assert "qa.toml" in output
    assert load_config(project).project.name == "shop"

    (project / "qa.toml").write_text("# my own settings\n", encoding="utf-8")
    code, output = _qa("init", str(project))

    assert code == 2
    assert _one_sentence(output) and "already exists" in output
    assert (project / "qa.toml").read_text(encoding="utf-8") == "# my own settings\n"


def test_doctor_prints_the_feature_list() -> None:
    code, output = _qa("doctor")

    assert code == 0
    assert "Profile:" in output and "Features" in output


def test_run_without_config_gives_one_sentence(tmp_path: Path) -> None:
    code, output = _qa("run", "--project", str(tmp_path))

    assert code == 2
    assert _one_sentence(output) and "qa.toml" in output


def test_run_outside_a_git_repository_gives_one_sentence(tmp_path: Path) -> None:
    (tmp_path / "qa.toml").write_text(MINI_TOML.format(python=json.dumps(sys.executable)), encoding="utf-8")

    code, output = _qa("run", "--project", str(tmp_path))

    assert code == 2
    assert _one_sentence(output) and "not a git repository" in output


def test_run_without_a_usable_sandbox_gives_one_sentence(tmp_path: Path) -> None:
    # The template asks for podman and sets no image: no machine can run that.
    project = tmp_path / "project"
    make_repo(project, {"a.txt": "a\n"})
    assert _qa("init", str(project))[0] == 0

    code, output = _qa("run", "--project", str(project))

    assert code == 2
    assert _one_sentence(output)
    assert "podman" in output or "sandbox image" in output


def test_run_refuses_an_unknown_trigger(tmp_path: Path) -> None:
    code, output = _qa("run", "--project", str(tmp_path), "--trigger", "weekly")

    assert code == 2
    assert "Traceback" not in output


def test_report_without_a_store_gives_one_sentence(qa_home: Path) -> None:
    code, output = _qa("report")

    assert code == 2
    assert _one_sentence(output) and "no store" in output
    assert not qa_home.exists()  # asking for a report creates nothing


def test_run_then_report(tmp_path: Path, qa_home: Path) -> None:
    project = tmp_path / "mini"
    files = {
        "qa.toml": MINI_TOML.format(python=json.dumps(sys.executable)),
        "tests/test_mini.py": "def test_bad():\n    assert 1 == 2\n",
    }
    make_repo(project, files)

    code, output = _qa("run", "--project", str(project))

    assert code == 1  # one new finding
    assert "Run 1: mini" in output
    assert "Findings: 1 new, 0 known, 0 resolved" in output
    assert "not isolated" in output
    assert f"Report (Markdown): {qa_home / 'reports' / 'run-1.md'}" in output
    assert (qa_home / "reports" / "run-1.html").is_file()

    code, output = _qa("run", "--project", str(project), "--commit", "HEAD", "--trigger", "nightly")

    assert code == 0  # the same finding is known now
    assert "Findings: 0 new, 1 known, 0 resolved" in output

    code, text = _qa("report", "--project", str(project))
    assert code == 0 and text.startswith("Run 2: mini")

    code, markdown = _qa("report", "--run", "1", "--format", "md")
    assert code == 0 and "test_mini.py::test_bad" in markdown and markdown != text

    code, page = _qa("report", "--run", "1", "--format", "html")
    assert code == 0 and "<html" in page.lower()

    code, output = _qa("report", "--run", "99")
    assert code == 2
    assert _one_sentence(output) and "no run" in output
