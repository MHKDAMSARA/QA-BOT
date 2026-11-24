"""Tests for the commands that use the local model: "qa ask ... --explain",
"qa ask auto" and "qa model check". The model is a fake server."""

from __future__ import annotations

import json
import socket
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from qa import cli, recipes
from qa.cli import app
from qa.llm import CUTS_PROMPTS
from qa.models import CoverageFile, FindingKind, ProofLevel, Severity, TestOutcome
from qa.store import Store
from tests.fake_ollama import MODEL, FakeOllama
from tests.history_helpers import add_run, finding, fingerprint, result, test_id

SUMMARY_REPLY = json.dumps(
    {
        "can_answer": True,
        "sentences": [
            {"text": "Run 1 had 3 tests and 1 of them failed.", "labels": ["S2"]},
            {"text": "There were 777 failed tests.", "labels": ["S2"]},  # a number that the model made
        ],
    }
)
CHECK_REPLY = json.dumps(
    {"word": "ready", "number": 7, "sentence": "The code adds the price of every item of an order to get the total sum."}
)


def _write_config(project: Path, llm: str) -> None:
    text = '[project]\nname = "demo"\n[sandbox]\nbackend = "none"\n' + llm
    (project / "qa.toml").write_text(text, encoding="utf-8")


def _llm_section(base_url: str, more: str = "") -> str:
    return f'[llm]\nenabled = true\nbase_url = "{base_url}"\nmodel = "{MODEL}"\ntimeout_s = 20\n{more}'


@pytest.fixture
def project(tmp_path: Path, ollama: FakeOllama, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project with one stored run and a config that points to the fake model server."""
    home = tmp_path / "home"
    monkeypatch.setenv("QA_HOME", str(home))
    with Store.open(home / "qa.sqlite") as store:
        add_run(
            store,
            results=[
                result("ok", duration=0.5),
                result("bad", TestOutcome.FAILED, 2.0, "AssertionError", "assert 1 == 2"),
                result("flake", TestOutcome.FLAKY, 0.1, "RuntimeError", "first try"),
            ],
            findings=[
                finding(test_id("bad"), FindingKind.TEST_FAILURE, proof=ProofLevel.REPRODUCED, message="assert 1 == 2"),
                finding(test_id("flake"), FindingKind.FLAKY_TEST),
                finding("sql-rule", severity=Severity.HIGH, line=6, message="Possible SQL injection."),
            ],
            coverage=[CoverageFile(path="app/x.py", lines_valid=10, lines_covered=8)],
        )
    folder = tmp_path / "project"
    folder.mkdir()
    _write_config(folder, _llm_section(ollama.base_url))
    return folder


def _qa(*args: str) -> tuple[int, str]:
    outcome = CliRunner().invoke(app, list(args))
    assert "Traceback" not in outcome.output
    return outcome.exit_code, outcome.output


def _last_line(output: str) -> str:
    return output.strip().splitlines()[-1]


# ---- qa ask ... --explain --------------------------------------------------


def test_explain_prints_the_evidence_and_then_the_checked_summary(project: Path, ollama: FakeOllama) -> None:
    ollama.answers = [SUMMARY_REPLY]
    code, output = _qa("ask", "summary", "--explain", "--project", str(project))
    assert code == 0
    evidence, summary = output.split("Summary by the local model", 1)
    assert evidence.startswith("Question: What happened in run 1?\n")
    assert "[S2] run 1, test results" in evidence and "3 tests: 1 passed, 1 failed" in evidence
    assert cli.WAIT_NOTE in evidence and recipes.EVIDENCE_ONLY not in output
    assert summary.startswith(f" {MODEL}. It read 5 of 5 piece(s) of evidence.\n")
    assert "  - Run 1 had 3 tests and 1 of them failed. [S2]\n" in summary
    assert "777 failed tests" not in output and "1 sentence(s) of the model were removed" in summary
    assert "A model wrote this summary. It can be wrong" in summary and "Model time:" in summary

    code, again = _qa("ask", "summary", "--explain", "--project", str(project))
    assert code == 0 and "the answer comes from the log" in again
    assert len(ollama.questions()) == 1


def test_without_explain_the_model_server_is_not_touched(project: Path, ollama: FakeOllama) -> None:
    code, output = _qa("ask", "summary", "--project", str(project))
    assert code == 0 and output.endswith(recipes.EVIDENCE_ONLY + "\n")
    assert ollama.requests == []


@pytest.mark.parametrize("question", ["changed", "flaky", "coverage-gaps", "findings", "slowest", "not-tested"])
def test_every_fixed_question_can_be_explained(project: Path, ollama: FakeOllama, question: str) -> None:
    ollama.answers = [json.dumps({"can_answer": True, "sentences": [{"text": "It is in the evidence.", "labels": ["S1"]}]})]
    code, output = _qa("ask", question, "--explain", "--project", str(project))
    assert code == 0 and "  - It is in the evidence. [S1]\n" in output
    assert ollama.questions()[0]["messages"][1]["content"].startswith("EVIDENCE\n[S1] ")


def test_explain_when_the_model_is_off(project: Path, ollama: FakeOllama) -> None:
    for llm in ("", "[llm]\nenabled = false\nmodel = \"tiny\"\n"):
        _write_config(project, llm)
        code, output = _qa("ask", "summary", "--explain", "--project", str(project))
        assert code == 2
        assert "[S1] run 1" in output  # the evidence is printed before the problem
        assert _last_line(output) == cli.MODEL_OFF
    assert ollama.requests == []


def test_explain_problems_come_after_the_evidence_as_one_sentence(project: Path, ollama: FakeOllama) -> None:
    with closing(socket.socket()) as free:
        free.bind(("127.0.0.1", 0))
        closed_port = free.getsockname()[1]
    cases = [
        (_llm_section(f"http://127.0.0.1:{closed_port}"), "The model server does not answer. Is it running on this machine?"),
        (_llm_section("http://10.20.30.40:11434"), "must run on this machine"),
        ('[llm]\nenabled = true\nmodel = ""\n', "No model is set."),
        (_llm_section(ollama.base_url).replace(MODEL, "other-model"), 'does not have the model "other-model"'),
    ]
    for llm, words in cases:
        _write_config(project, llm)
        code, output = _qa("ask", "summary", "--explain", "--project", str(project))
        assert code == 2, llm
        assert "[S1] run 1" in output and words in _last_line(output), output
    assert ollama.questions() == []


def test_a_server_that_cuts_prompts_gives_no_summary(project: Path, ollama: FakeOllama) -> None:
    ollama.cuts_silently = True
    code, output = _qa("ask", "summary", "--explain", "--project", str(project))
    assert code == 2 and _last_line(output) == CUTS_PROMPTS
    assert "Summary by the local model" not in output and ollama.questions() == []


def test_explain_asks_nothing_when_the_question_fails_or_has_no_evidence(project: Path, ollama: FakeOllama) -> None:
    code, output = _qa("ask", "why-failed", "no_such_test", "--explain", "--project", str(project))
    assert code == 2 and len(output.strip().splitlines()) == 1 and "has no test with this ID" in output
    code, output = _qa("ask", "coverage-gaps", "--path", "nothing/here", "--explain", "--project", str(project))
    assert code == 0 and recipes.NO_EVIDENCE in output and "Summary by the local model" not in output
    assert ollama.requests == []


# ---- qa ask auto -----------------------------------------------------------


def test_auto_lets_the_model_pick_the_type_and_then_explains(project: Path, ollama: FakeOllama) -> None:
    ollama.answers = [
        json.dumps({"recipe": "why-failed", "argument": "bad"}),
        json.dumps({"can_answer": True, "sentences": [{"text": "The test bad failed with an AssertionError.", "labels": ["S1"]}]}),
    ]
    code, output = _qa("ask", "auto", "why", "is", "bad", "failing?", "--project", str(project))
    assert code == 0
    assert 'The model picked the question type "why-failed" with the text "bad".\n' in output
    assert "Question: Why did the test tests/test_a.py::bad fail?" in output and "Message: assert 1 == 2" in output
    assert "  - The test bad failed with an AssertionError. [S1]\n" in output
    pick, summary = ollama.questions()
    assert pick["messages"][1]["content"] == "QUESTION: why is bad failing?"
    # The summary answers the question in your own words.
    assert summary["messages"][1]["content"].endswith("\n\nQUESTION: why is bad failing?")


def test_auto_stops_when_no_type_fits_or_the_evidence_cannot_be_fetched(project: Path, ollama: FakeOllama) -> None:
    ollama.answers = [json.dumps({"recipe": "none", "argument": ""})]
    code, output = _qa("ask", "auto", "what is the weather?", "--project", str(project))
    assert code == 2 and "found no question type" in _last_line(output) and "Question:" not in output

    ollama.answers = [json.dumps({"recipe": "why-failed", "argument": "no_such_test"})]
    code, output = _qa("ask", "auto", "why did no_such_test fail?", "--project", str(project))
    assert code == 2 and "has no test with this ID" in _last_line(output)
    assert 'The model picked the question type "why-failed" with the text "no_such_test".' in output
    assert len(ollama.questions()) == 2  # no summary was asked for


def test_auto_needs_a_store_and_a_model(project: Path, ollama: FakeOllama, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(project, "")
    code, output = _qa("ask", "auto", "what happened?", "--project", str(project))
    assert code == 2 and output.strip() == cli.MODEL_OFF
    _write_config(project, _llm_section(ollama.base_url))
    monkeypatch.setenv("QA_HOME", str(tmp_path / "empty-home"))
    code, output = _qa("ask", "auto", "what happened?", "--project", str(project))
    assert code == 2 and output.strip() == 'There is no store yet. Use "qa run" first.'
    assert ollama.requests == []


# ---- qa review ... --explain -----------------------------------------------

FAILURE_REPLY = json.dumps({"sentences": [{"text": "The test expects that 1 is 2.", "labels": ["S1"]}], "kind": "test-bug"})
FINDING_REPLY = json.dumps({"sentences": [{"text": "The scanner reports a possible SQL injection.", "labels": ["S1"]}]})


def test_review_list_with_ideas_keeps_the_list_as_it_is(project: Path, ollama: FakeOllama) -> None:
    code, plain = _qa("review", "list", "--project", str(project))
    assert code == 0 and ollama.requests == []
    ollama.answers = [FAILURE_REPLY, FINDING_REPLY]
    code, output = _qa("review", "list", "--explain", "--project", str(project))
    assert code == 0
    # The list itself is the same text, with the same items in the same order.
    assert output.startswith(plain)
    ideas = output[len(plain) :]
    assert cli.IDEAS_HEAD in ideas and "They change no order and no decision." in ideas
    bad, sql, flake = (fingerprint(name)[:8] for name in (test_id("bad"), "sql-rule", test_id("flake")))
    lines = [line for line in ideas.splitlines() if line[:8] in (bad, sql, flake)]
    assert lines == [
        f"{bad}  probably a bug in the test itself. The test expects that 1 is 2.",
        f"{sql}  The scanner reports a possible SQL injection.",
        f"{flake}  flaky: the test failed, and then passed when it was run again alone (said by code, not by the model).",
    ]
    assert len(ollama.questions()) == 2  # the flaky test needs no model

    # The next morning: the same command takes the labels from the log.
    code, again = _qa("review", "list", "--explain", "--project", str(project))
    assert code == 0 and again.startswith(plain)
    assert [line for line in again[len(plain) :].splitlines() if line[:8] in (bad, sql, flake)] == lines
    assert len(ollama.questions()) == 2
    # No label changed a decision or the order.
    assert _qa("review", "list", "--project", str(project)) == (0, plain)


def test_review_show_with_the_idea_of_the_model(project: Path, ollama: FakeOllama) -> None:
    bad = fingerprint(test_id("bad"))[:8]
    code, plain = _qa("review", "show", bad, "--project", str(project))
    ollama.answers = [FAILURE_REPLY]
    code, output = _qa("review", "show", bad, "--explain", "--project", str(project))
    assert code == 0 and output.startswith(plain)
    assert "Question: Why did the test tests/test_a.py::bad fail?" in output and "[S1] run 1, test result" in output
    assert f"Idea of the local model {MODEL}: probably a bug in the test itself.\n" in output
    assert "  - The test expects that 1 is 2. [S1]\n" in output and "it changes nothing: you decide." in output
    assert "No decision yet." in output  # the label did not decide anything


def test_review_ideas_without_a_model(project: Path, ollama: FakeOllama) -> None:
    _write_config(project, "")
    code, plain = _qa("review", "list", "--project", str(project))
    code, output = _qa("review", "list", "--explain", "--project", str(project))
    assert code == 2 and output.startswith(plain) and _last_line(output) == cli.MODEL_OFF
    # A flaky test is labelled by code: that works without a model.
    flake = fingerprint(test_id("flake"))[:8]
    code, output = _qa("review", "show", flake, "--explain", "--project", str(project))
    assert code == 0 and "Label by code: flaky" in output
    assert ollama.requests == []


# ---- qa model check --------------------------------------------------------


def test_model_check_tests_the_server_and_measures_the_speed(project: Path, ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.answers = [CHECK_REPLY]
    code, output = _qa("model", "check", "--project", str(project))
    assert code == 0, output
    assert cli.CHECK_NOTE in output
    assert f"  server: {ollama.base_url}, on this machine, version 0.99.0\n" in output
    assert f"  model: {MODEL} (1B, Q4_K_M, 1.2 GB)\n" in output
    assert "  model file ID: dddddddddddd\n" in output
    assert "  window: 4096 tokens (the model allows up to 32768)\n" in output
    assert "  OK     long prompt: the server refuses a prompt that is too long." in output
    assert "  OK     answer form:" in output
    assert "tokens per second and writes" in output and "not measured" not in output
    assert "one question with a full prompt takes up to about" in output
    assert f"  log of all model calls: {tmp_path / 'home' / 'llm.sqlite'}\n" in output
    assert output.endswith("Result: the model can be used.\n")
    # The test question holds nothing of the project, and it is never answered from the log.
    (question,) = ollama.questions()
    assert "demo" not in json.dumps(question["messages"]) and "tests/test_a.py" not in json.dumps(question["messages"])
    ollama.answers = [CHECK_REPLY]
    _qa("model", "check", "--project", str(project))
    assert len(ollama.questions()) == 2 and len(ollama.long_prompt_tests()) == 2


def test_model_check_works_with_the_smallest_window(project: Path, ollama: FakeOllama) -> None:
    more = "context_tokens = 1024\nprompt_tokens = 200\nmax_output_tokens = 124\n"
    _write_config(project, _llm_section(ollama.base_url, more))
    ollama.answers = [CHECK_REPLY]
    code, output = _qa("model", "check", "--project", str(project))
    assert code == 0 and "  window: 1024 tokens" in output, output


def test_model_check_fails_for_a_server_that_cuts_prompts(project: Path, ollama: FakeOllama) -> None:
    ollama.cuts_silently = True
    code, output = _qa("model", "check", "--project", str(project))
    assert code == 2
    assert f"  FAILED long prompt: {CUTS_PROMPTS}\n" in output
    assert output.endswith("Result: the model cannot be used like this.\n")
    assert ollama.questions() == []  # the test question is not sent to such a server


def test_model_check_fails_when_the_model_does_not_follow_the_form(project: Path, ollama: FakeOllama) -> None:
    ollama.answers = [json.dumps({"word": "maybe", "number": 3, "sentence": "x"})]
    code, output = _qa("model", "check", "--project", str(project))
    assert code == 2 and "  FAILED answer form: the model did not follow a very simple instruction." in output

    ollama.answers = ["not JSON", "also not JSON"]
    code, output = _qa("model", "check", "--project", str(project))
    assert code == 2 and "  FAILED test question: The model did not answer in the form" in output
    assert output.endswith("Result: the model cannot be used like this.\n")


def test_model_check_problems_are_one_sentence(project: Path, ollama: FakeOllama) -> None:
    _write_config(project, "")
    code, output = _qa("model", "check", "--project", str(project))
    assert code == 2 and output.strip() == cli.MODEL_OFF
    _write_config(project, _llm_section(ollama.base_url).replace(MODEL, "other-model"))
    code, output = _qa("model", "check", "--project", str(project))
    assert code == 2 and 'does not have the model "other-model"' in _last_line(output)
    code, output = _qa("model", "check", "--project", str(project / "no-such-folder"))
    assert code == 2 and "Config file not found" in output


def test_help_shows_the_model_commands() -> None:
    code, output = _qa("ask", "--help")
    assert code == 0 and "auto" in output
    code, output = _qa("ask", "summary", "--help")
    assert code == 0 and "--explain" in output
    code, output = _qa("model", "--help")
    assert code == 0 and "check" in output
