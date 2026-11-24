"""Tests for "qa ask" and "qa review" on the store of one real run.

The run is real: a git repository, real pytest, the real index. It is
made once for this file, because it takes a few seconds.
"""

from __future__ import annotations

import io
import re
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

import qa.cli as cli
from qa.cli import app
from qa.index import index_file
from qa.models import RunStatus
from qa.paths import QaPaths
from qa.pipeline import run_pipeline
from qa.redact import MASK_TEXT
from tests.test_e2e import FAKE_SECRET, _make_project

ITEM_LINE = re.compile(r"^([0-9a-f]{8,})  ", re.MULTILINE)


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """One project with one finished run: (project folder, tool folder)."""
    root = tmp_path_factory.mktemp("ask-review")
    project = root / "project"
    _make_project(project, root / "counter")
    home = (root / "qa-home").resolve()
    result = run_pipeline(project, QaPaths(home=home))
    assert result.status is RunStatus.FINISHED, result.message
    return project, home


@pytest.fixture(autouse=True)
def qa_home(world: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("QA_HOME", str(world[1]))
    return world[1]


@pytest.fixture
def project(world: tuple[Path, Path]) -> str:
    return str(world[0])


def _qa(*args: str) -> tuple[int, str]:
    result = CliRunner().invoke(app, list(args))
    return result.exit_code, result.output


def _one_sentence(output: str) -> bool:
    return len(output.strip().splitlines()) == 1 and "Traceback" not in output


# ---- qa ask ----------------------------------------------------------------


def test_ask_summary(project: str) -> None:
    code, output = _qa("ask", "summary", "--project", project)
    assert code == 0
    assert output.startswith("Question: What happened in run 1?\n")
    assert "3 tests: 1 passed, 1 failed, 0 with an error, 0 skipped, 1 flaky." in output
    assert "[S1] run 1" in output and "[S5] run 1, not tested" in output


def test_ask_why_failed_shows_the_code_from_the_index_with_the_secret_masked(project: str) -> None:
    code, output = _qa("ask", "why-failed", "test_always_fails", "--project", project)
    assert code == 0
    assert "had the outcome: failed." in output
    assert "The failure was reproduced" in output
    assert "(test_always_fails), test" in output and "def test_always_fails():" in output
    assert MASK_TEXT in output and FAKE_SECRET not in output


def test_ask_code_never_shows_the_secret(project: str, qa_home: Path) -> None:
    code, output = _qa("ask", "code", "API_TOKEN", "settings", "--project", project)
    assert code == 0
    assert "app/settings.py lines 1-1, code" in output
    assert f'API_TOKEN = "{MASK_TEXT}"' in output
    assert FAKE_SECRET not in output
    index_path = index_file(qa_home / "index", "e2e-demo")
    assert index_path.is_file() and FAKE_SECRET.encode() not in index_path.read_bytes()


@pytest.mark.parametrize("question", ["changed", "flaky", "coverage-gaps", "findings", "slowest", "not-tested"])
def test_every_other_question_gives_evidence(project: str, question: str) -> None:
    code, output = _qa("ask", question, "--project", project)
    assert code == 0
    assert output.startswith("Question: ") and "[S1] " in output and "Traceback" not in output
    assert FAKE_SECRET not in output


def test_ask_problems_give_one_sentence_and_exit_code_2(project: str, tmp_path: Path) -> None:
    cases = [
        (("ask", "summary", "--run", "99", "--project", project), "There is no run with the ID 99."),
        (("ask", "why-failed", "nothing_like_this", "--project", project), "has no test with this ID"),
        (("ask", "code", "?", "--project", project), "Give one or more words"),
        (("ask", "summary", "--project", str(tmp_path)), "Config file not found"),
    ]
    for args, words in cases:
        code, output = _qa(*args)
        assert code == 2, args
        assert _one_sentence(output) and words in output, output


def test_without_a_store_every_command_says_what_to_do(project: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QA_HOME", str(tmp_path / "empty-home"))
    for args in (("ask", "summary"), ("ask", "code", "words"), ("review", "list"), ("review", "accept", "12345678")):
        code, output = _qa(*args, "--project", project)
        assert code == 2
        assert _one_sentence(output) and 'Use "qa run" first' in output


def test_help_lists_the_questions_and_the_review_commands() -> None:
    code, output = _qa("ask", "--help")
    assert code == 0
    for name in ("summary", "why-failed", "changed", "flaky", "coverage-gaps", "findings", "slowest", "not-tested", "code"):
        assert name in output
    code, output = _qa("review", "--help")
    assert code == 0
    for name in ("list", "show", "accept", "reject", "later"):
        assert name in output


# ---- qa review -------------------------------------------------------------


def test_review_list_and_decisions(project: str) -> None:
    code, output = _qa("review", "list", "--project", project)
    assert code == 0
    assert "4 item(s) wait for your decision. Showing 4." in output
    assert FAKE_SECRET not in output
    ids = ITEM_LINE.findall(output)
    assert len(ids) == 4
    # The reproduced test failure has the highest proof level: it is the first item.
    assert "Reproduced failure (reproduced)" in output.split(ids[0], 1)[1].splitlines()[0]

    code, output = _qa("review", "show", ids[0], "--project", project)
    assert code == 0 and "No decision yet." in output and "First seen in run 1." in output

    code, output = _qa("review", "reject", ids[1], "--reason", "no good reason", "--project", project)
    assert code == 2 and _one_sentence(output) and "give one of these reasons" in output
    code, output = _qa("review", "reject", ids[1], "--project", project)  # the reason is missing
    assert code == 2 and "Traceback" not in output

    code, output = _qa("review", "accept", ids[0], "--project", project)
    assert code == 0 and "Bug (confirmed by you)" in output and "Your decision: accept" in output
    code, output = _qa("review", "reject", ids[1], "--reason", "false-positive", "--project", project)
    assert code == 0 and "Your decision: reject (false-positive)" in output
    code, output = _qa("review", "later", ids[2], "--project", project)
    assert code == 0 and "Your decision: later" in output

    code, output = _qa("review", "list", "--limit", "1", "--project", project)
    assert code == 0
    assert "2 item(s) wait for your decision. Showing 1." in output
    assert "1 more item(s) are waiting." in output
    assert "2 item(s) of this run already have your decision." in output
    assert ITEM_LINE.findall(output) == [ids[3]]  # the "later" item is behind it

    code, output = _qa("review", "accept", "not-an-id", "--project", project)
    assert code == 2 and _one_sentence(output)


# ---- output ----------------------------------------------------------------


def test_a_character_that_the_console_cannot_show_does_not_stop_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="ascii")  # strict: this would raise on "é"
    monkeypatch.setattr(sys, "stdout", stream)
    cli._prepare_output()
    print("café ├", flush=True)
    assert raw.getvalue().strip() == b"caf? ?"
