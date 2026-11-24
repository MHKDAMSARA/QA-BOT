"""Tests for the labels of the model: the kind of a failed test and the
explanation of a scanner finding. The model is a fake server."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from qa import labels
from qa.index import code_at, update_index
from qa.labels import Label, code_label, evidence_for, label_finding, render_label, render_line
from qa.llm import LlmClient
from qa.models import FindingKind, LlmConfig, ProofLevel, RunInfo, Severity, StoredFinding, TestOutcome
from qa.recipes import Answer, Context
from qa.store import Store
from tests.fake_ollama import MODEL, FakeOllama
from tests.history_helpers import COMMIT_A, add_run, finding, fingerprint, result, test_id

SECRET_MESSAGE = "found the key sk_live_abc"
X_SOURCE = "def compute(a, b):\n    return a - b\n\n\ndef other():\n    return compute(1, 2)\n"


@pytest.fixture
def ctx(tmp_path: Path) -> Iterator[Context]:
    home = tmp_path / "home"
    with Store.open(home / "qa.sqlite") as store:
        add_run(
            store,
            results=[
                result("ok"),
                result("bad", TestOutcome.FAILED, 0.2, "AssertionError", "assert 1 == 2", "app/x.py:compute"),
                result("flake", TestOutcome.FLAKY, 0.4, "RuntimeError", "first try"),
            ],
            findings=[
                finding(test_id("bad"), FindingKind.TEST_FAILURE, proof=ProofLevel.REPRODUCED, message="assert 1 == 2"),
                finding(test_id("flake"), FindingKind.FLAKY_TEST),
                finding("sql-rule", severity=Severity.HIGH, line=6, message="Possible SQL injection."),
                finding("sql-rule-2", rule_id="sql-rule", path="app/y.py", line=9),
                finding("secret-rule", FindingKind.SECRET, Severity.CRITICAL, message=SECRET_MESSAGE),
            ],
        )
        yield Context(store=store, project="demo", project_dir=tmp_path / "not-a-repository", index_path=home / "index.sqlite")


def _run(ctx: Context) -> RunInfo:
    run = ctx.store.last_run("demo")
    assert run is not None
    return run


def _finding(ctx: Context, name: str) -> StoredFinding:
    return next(f for f in ctx.store.findings_for_run(_run(ctx).id) if f.fingerprint == fingerprint(name))


def _index(ctx: Context, tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "app").mkdir(parents=True)
    (src / "app" / "x.py").write_text(X_SOURCE, encoding="utf-8", newline="\n")
    update_index(ctx.index_path, "demo", COMMIT_A, src)


def _client(ollama: FakeOllama, tmp_path: Path, **changes: Any) -> LlmClient:
    values: dict[str, Any] = {"enabled": True, "base_url": ollama.base_url, "model": MODEL, "timeout_s": 20}
    values.update(changes)
    return LlmClient(LlmConfig(**values), tmp_path / "llm-home" / "llm.sqlite")


def _reply(*sentences: tuple[str, list[str]], **more: str) -> str:
    return json.dumps({"sentences": [{"text": text, "labels": names} for text, names in sentences], **more})


def _label(ollama: FakeOllama, tmp_path: Path, ctx: Context, name: str, reply: str) -> Label:
    found = _finding(ctx, name)
    ollama.answers = [reply]
    return label_finding(_client(ollama, tmp_path), evidence_for(ctx, _run(ctx), found), found)


# ---- the evidence ----------------------------------------------------------


def test_the_evidence_of_a_failed_test_is_the_why_failed_evidence(ctx: Context) -> None:
    answer = evidence_for(ctx, _run(ctx), _finding(ctx, test_id("bad")))
    assert answer.recipe == "why-failed" and "Message: assert 1 == 2" in answer.evidence[0].text


def test_the_evidence_of_a_scanner_finding(ctx: Context, tmp_path: Path) -> None:
    _index(ctx, tmp_path)
    answer = evidence_for(ctx, _run(ctx), _finding(ctx, "sql-rule"))
    first, same_rule, code = answer.evidence
    assert answer.recipe == "finding" and answer.question == f"What does the finding {fingerprint('sql-rule')[:8]} say?"
    assert "severity high" in first.text and "sql-rule in app/x.py line 6, tool tool" in first.text
    assert "Possible SQL injection." in first.text and "First seen in run 1." in first.text
    # Code says which other findings come from the same rule: a hint for duplicates.
    assert same_rule.text == "The same rule reports 1 more finding(s) in this run: app/y.py line 9."
    assert code.source == "app/x.py lines 5-6 (other), code" and "return compute(1, 2)" in code.text


def test_without_a_current_index_the_evidence_has_no_code_and_says_why(ctx: Context) -> None:
    answer = evidence_for(ctx, _run(ctx), _finding(ctx, "sql-rule"))
    assert len(answer.evidence) == 2 and answer.notes == ["There is no code index yet. So no code is shown."]


def test_the_evidence_of_a_secret_finding_has_no_message_and_no_code(ctx: Context, tmp_path: Path) -> None:
    _index(ctx, tmp_path)
    answer = evidence_for(ctx, _run(ctx), _finding(ctx, "secret-rule"))
    text = "\n".join(item.text for item in answer.evidence)
    assert len(answer.evidence) == 1 and "sk_live" not in text and "secret-rule in app/x.py line 3" in text


def test_code_at_gives_the_piece_that_holds_a_line(ctx: Context, tmp_path: Path) -> None:
    _index(ctx, tmp_path)
    assert [hit.symbol for hit in code_at(ctx.index_path, "app/x.py", 2)] == ["compute"]
    assert [hit.symbol for hit in code_at(ctx.index_path, "app/x.py", 6)] == ["other"]
    assert code_at(ctx.index_path, "app/x.py", 99) == [] and code_at(ctx.index_path, "app/none.py", 1) == []


# ---- the label of a failed test --------------------------------------------


def test_the_model_picks_the_kind_of_a_failed_test(ollama: FakeOllama, tmp_path: Path, ctx: Context) -> None:
    label = _label(
        ollama, tmp_path, ctx, test_id("bad"), _reply(("The test expects that 1 is 2.", ["S1"]), kind="test-bug")
    )
    assert label.kind == "test-bug" and not label.by_code and label.model == MODEL
    assert [(s.text, s.labels) for s in label.sentences] == [("The test expects that 1 is 2.", ["S1"])]

    (body,) = ollama.questions()
    system, user = (message["content"] for message in body["messages"])
    for kind in labels.FAILURE_KINDS:
        assert f"- {kind}:" in system
    assert user.startswith("EVIDENCE\n[S1] run 1, test result\n") and user.endswith("END OF EVIDENCE")
    form = body["format"]
    assert list(form["properties"]) == ["sentences", "kind"]  # the reasons first, then the kind
    assert form["properties"]["kind"]["enum"] == list(labels.FAILURE_KINDS)
    assert form["properties"]["sentences"]["maxItems"] == 2
    assert body["options"]["num_predict"] == labels.LABEL_OUTPUT_TOKENS


def test_a_kind_needs_a_checked_reason(ollama: FakeOllama, tmp_path: Path, ctx: Context) -> None:
    # The only sentence has a number that is nowhere in the evidence.
    label = _label(ollama, tmp_path, ctx, test_id("bad"), _reply(("777 things are wrong.", ["S1"]), kind="product-bug"))
    assert label.kind == "unknown" and label.sentences == [] and label.removed == 1
    assert labels.NO_REASON in render_label(label) and "product" not in render_label(label)


def test_a_kind_outside_the_list_becomes_unknown(ollama: FakeOllama, tmp_path: Path, ctx: Context) -> None:
    label = _label(ollama, tmp_path, ctx, test_id("bad"), _reply(("The test failed.", ["S1"]), kind="delete the test"))
    assert label.kind == "unknown" and len(label.sentences) == 1


def test_a_flaky_test_is_labelled_by_code(ollama: FakeOllama, tmp_path: Path, ctx: Context) -> None:
    label = _label(ollama, tmp_path, ctx, test_id("flake"), "not used")
    assert label.kind == "flaky" and label.by_code and ollama.requests == []
    assert code_label(Answer(recipe="x", question="x"), _finding(ctx, test_id("bad"))) == Label(
        fingerprint=fingerprint(test_id("bad")), kind="unknown", by_code=True
    )


# ---- the explanation of a scanner finding ----------------------------------


def test_a_scanner_finding_gets_sentences_and_no_kind(ollama: FakeOllama, tmp_path: Path, ctx: Context) -> None:
    label = _label(
        ollama,
        tmp_path,
        ctx,
        "sql-rule",
        _reply(
            ("The scanner reports a possible SQL injection in app/x.py line 6.", ["S1"]),
            ("The same rule reports 1 more finding in app/y.py line 9.", ["S2"]),
            ("A third sentence.", ["S1"]),
        ),
    )
    assert label.kind == "" and len(label.sentences) == 2 and label.removed == 1
    (body,) = ollama.questions()
    assert "Do not say that it is a real problem" in body["messages"][0]["content"]
    assert list(body["format"]["properties"]) == ["sentences"]


def test_the_same_finding_gets_its_label_from_the_log(ollama: FakeOllama, tmp_path: Path, ctx: Context) -> None:
    reply = _reply(("The test expects that 1 is 2.", ["S1"]), kind="test-bug")
    first = _label(ollama, tmp_path, ctx, test_id("bad"), reply)
    again = _label(ollama, tmp_path, ctx, test_id("bad"), "not used")
    assert again.from_cache and again.kind == first.kind == "test-bug" and len(ollama.questions()) == 1
    assert "comes from the log" in render_label(again)


def test_a_label_changes_nothing_in_the_store(ollama: FakeOllama, tmp_path: Path, ctx: Context) -> None:
    before = [f.model_dump() for f in ctx.store.findings_for_run(_run(ctx).id)]
    audit = len(ctx.store.audit_entries())
    _label(ollama, tmp_path, ctx, test_id("bad"), _reply(("The test expects that 1 is 2.", ["S1"]), kind="product-bug"))
    assert [f.model_dump() for f in ctx.store.findings_for_run(_run(ctx).id)] == before
    assert len(ctx.store.audit_entries()) == audit and ctx.store.review_decisions("demo") == {}


# ---- text ------------------------------------------------------------------


def test_render_of_labels() -> None:
    sentence = labels.SummarySentence(text="The test expects that 1 is 2.", labels=["S1", "S4"])
    by_model = Label(fingerprint="f" * 32, kind="test-bug", model="m:7b", sentences=[sentence], removed=1, seconds=31.6)
    assert render_line("ffffffff", by_model) == "ffffffff  probably a bug in the test itself. The test expects that 1 is 2."
    assert render_label(by_model) == (
        "Idea of the local model m:7b: probably a bug in the test itself.\n"
        "  - The test expects that 1 is 2. [S1][S4]\n"
        "Note: 1 sentence(s) of the model were removed. They named no piece of evidence, "
        "or had a number that is not in the evidence.\n"
        f"{labels.WARNING}\n"
        "Model time: 32 seconds.\n"
    )
    explained = Label(fingerprint="e" * 32, model="m:7b", sentences=[sentence])
    assert render_line("eeeeeeee", explained) == "eeeeeeee  The test expects that 1 is 2."
    assert render_label(explained).startswith("Idea of the local model m:7b about this finding:\n  - ")
    flaky = Label(fingerprint="a" * 32, kind="flaky", by_code=True)
    assert render_line("aaaaaaaa", flaky) == f"aaaaaaaa  {labels.FLAKY_WORDS} (said by code, not by the model)."
    assert render_label(flaky) == f"Label by code: {labels.FLAKY_WORDS}. The model was not asked.\n"
    nothing = Label(fingerprint="b" * 32, by_code=True)
    assert render_line("bbbbbbbb", nothing) == "bbbbbbbb  no evidence, so no idea."
    assert "it was not asked" in render_label(nothing)
