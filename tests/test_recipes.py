"""Tests for qa.recipes: every fixed question gives evidence, or says that there is none."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from qa import recipes
from qa.index import update_index
from qa.models import CoverageFile, FindingKind, NotTested, ProofLevel, ReviewChoice, Severity, TestOutcome
from qa.recipes import Answer, AskError, Context, render_answer
from qa.store import Store
from tests.history_helpers import COMMIT_A, COMMIT_B, add_run, finding, fingerprint, result, test_id
from tests.test_checkout import git, make_repo

FAILED = TestOutcome.FAILED
SECRET_MESSAGE = "the secret scanner printed sk_live_abc"
X_SOURCE = "def compute(a, b):\n    return a - b\n\n\ndef other():\n    return compute(1, 2)\n"


@pytest.fixture
def ctx(tmp_path: Path) -> Iterator[Context]:
    home = tmp_path / "home"
    with Store.open(home / "qa.sqlite") as store:
        yield Context(store=store, project="demo", project_dir=tmp_path / "not-a-repository", index_path=home / "index.sqlite")


@pytest.fixture
def runs(ctx: Context) -> tuple[int, int]:
    """Run 1 is green. Run 2 (another commit) has failures and findings."""
    store = ctx.store
    run_1 = add_run(
        store,
        commit=COMMIT_A,
        results=[result("ok", duration=0.5), result("x", duration=0.1), result("slow", duration=2.0)],
        coverage=[
            CoverageFile(path="app/x.py", lines_valid=10, lines_covered=8),
            CoverageFile(path="app/big.py", lines_valid=100, lines_covered=40),
            CoverageFile(path="lib/z.py", lines_valid=5, lines_covered=5),
        ],
    )
    run_2 = add_run(
        store,
        commit=COMMIT_B,
        results=[
            result("ok", duration=0.5),
            result("x", FAILED, 0.2, "AssertionError", "assert 1 == 2", "app/x.py:compute"),
            result("new", TestOutcome.ERROR, 0.3, "ValueError", "bad value"),
            result("flake", TestOutcome.FLAKY, 0.4, "RuntimeError", "first try"),
            result("slow", duration=3.0),
        ],
        findings=[
            finding(test_id("x"), FindingKind.TEST_FAILURE, proof=ProofLevel.REPRODUCED, message="AssertionError: assert 1 == 2"),
            finding(test_id("flake"), FindingKind.FLAKY_TEST),
            finding("sast-high", severity=Severity.HIGH),
            finding("sast-low", severity=Severity.LOW),
            finding("secret-rule", FindingKind.SECRET, Severity.CRITICAL, message=SECRET_MESSAGE),
        ],
        coverage=[
            CoverageFile(path="app/x.py", lines_valid=10, lines_covered=5),
            CoverageFile(path="app/big.py", lines_valid=100, lines_covered=40),
        ],
        not_tested=[NotTested(area="dependency scan", reason="osv-scanner is not installed in the sandbox.")],
    )
    add_run(store, project="other", commit=COMMIT_A, results=[result("elsewhere")])
    return run_1, run_2


def _index(ctx: Context, tmp_path: Path, commit: str) -> None:
    src = tmp_path / "src"
    (src / "app").mkdir(parents=True, exist_ok=True)
    (src / "app" / "x.py").write_text(X_SOURCE, encoding="utf-8", newline="\n")
    update_index(ctx.index_path, "demo", commit, src)


def _texts(answer: Answer) -> list[str]:
    return [item.text for item in answer.evidence]


def _all(answer: Answer) -> str:
    return "\n".join([*(f"{item.source}: {item.text}" for item in answer.evidence), *answer.notes])


# ---- picking the run -------------------------------------------------------


def test_a_question_needs_a_run_of_this_project(ctx: Context, runs: tuple[int, int]) -> None:
    other_run = runs[1] + 1
    with pytest.raises(AskError, match="There is no run with the ID 999"):
        recipes.summary(ctx, 999)
    with pytest.raises(AskError, match="belongs to another project"):
        recipes.summary(ctx, other_run)
    empty = Context(store=ctx.store, project="never-ran", project_dir=ctx.project_dir, index_path=ctx.index_path)
    for ask in (recipes.summary, recipes.flaky, recipes.not_tested, recipes.changed, recipes.slowest):
        with pytest.raises(AskError, match='Use "qa run" first'):
            ask(empty)


# ---- summary ---------------------------------------------------------------


def test_summary_gives_the_numbers_of_the_store(ctx: Context, runs: tuple[int, int]) -> None:
    answer = recipes.summary(ctx)
    assert answer.recipe == "summary" and answer.question == "What happened in run 2?"
    assert [item.label for item in answer.evidence] == ["S1", "S2", "S3", "S4", "S5"]
    texts = _texts(answer)
    assert f"tested commit {COMMIT_B[:10]}" in texts[0]
    assert texts[1] == "5 tests: 2 passed, 1 failed, 1 with an error, 0 skipped, 1 flaky."
    assert texts[2] == "The tests ran 45 of 110 lines (40.9%)."
    assert texts[3].startswith("5 findings were seen: 5 new and 0 known from earlier runs.")
    assert "1 flaky test, 2 sast, 1 secret, 1 test failure" in texts[3]
    assert texts[4] == "1 area(s) were not tested: dependency scan."
    first = _texts(recipes.summary(ctx, runs[0]))
    assert first[1] == "3 tests: 3 passed, 0 failed, 0 with an error, 0 skipped, 0 flaky."
    assert first[4] == "Nothing that was planned was left out."


# ---- why-failed ------------------------------------------------------------


def test_why_failed_shows_result_proof_history_and_code(ctx: Context, runs: tuple[int, int], tmp_path: Path) -> None:
    _index(ctx, tmp_path, COMMIT_B)
    answer = recipes.why_failed(ctx, test_id("x"))
    assert answer.notes == []
    result_text, proof, history, code = _texts(answer)
    assert "had the outcome: failed." in result_text
    assert "Error type: AssertionError" in result_text and "Message: assert 1 == 2" in result_text
    assert "Place in the code of the project: app/x.py:compute" in result_text
    assert proof.startswith("The failure was reproduced") and "First seen in run 2" in proof
    assert history == f"run 1 (commit {COMMIT_A[:10]}): passed."
    assert answer.evidence[3].source == "app/x.py lines 1-2 (compute), code"
    assert code == "def compute(a, b):\n    return a - b"


def test_why_failed_finds_a_test_by_a_part_of_its_id(ctx: Context, runs: tuple[int, int]) -> None:
    assert test_id("flake") in recipes.why_failed(ctx, "::flake").question
    with pytest.raises(AskError, match="5 tests of run 2 match this text"):
        recipes.why_failed(ctx, "tests/test_a.py")
    with pytest.raises(AskError, match="has no test with this ID"):
        recipes.why_failed(ctx, "no_such_test")
    with pytest.raises(AskError, match="Give the ID of the test"):
        recipes.why_failed(ctx, "   ")


def test_why_failed_is_honest_about_a_test_that_passed_or_is_flaky(ctx: Context, runs: tuple[int, int]) -> None:
    passed = recipes.why_failed(ctx, test_id("ok"))
    assert passed.notes == ["The test did not fail in this run."]
    assert "had the outcome: passed." in passed.evidence[0].text
    flaky = _all(recipes.why_failed(ctx, test_id("flake")))
    assert "passed when it was run again alone. So it is flaky." in flaky
    assert "No earlier finished run has this test." in flaky


def test_why_failed_shows_no_code_from_an_index_of_another_commit(
    ctx: Context, runs: tuple[int, int], tmp_path: Path
) -> None:
    without = recipes.why_failed(ctx, test_id("x"))
    assert without.notes == ["There is no code index yet. So no code is shown."]
    _index(ctx, tmp_path, COMMIT_A)  # the index is for the OLD commit
    stale = recipes.why_failed(ctx, test_id("x"))
    assert len(stale.evidence) == 3 and "return a - b" not in _all(stale)
    assert stale.notes == [
        f"The code index is for commit {COMMIT_A[:10]}, but run 2 tested commit {COMMIT_B[:10]}. So no code is shown."
    ]


# ---- changed ---------------------------------------------------------------


def test_changed_compares_with_the_last_green_run(ctx: Context, runs: tuple[int, int]) -> None:
    answer = recipes.changed(ctx)
    texts = _texts(answer)
    assert "It is not green" in texts[0]
    assert texts[1].startswith(f"The last green run before it is run 1. It tested commit {COMMIT_A[:10]}")
    assert f"1 test(s) passed in run 1 and fail now: {test_id('x')}" in texts
    assert f"1 failing test(s) were not in run 1: {test_id('new')}" in texts
    # The project folder of this test is not a git repository.
    assert len(answer.notes) == 1 and answer.notes[0].startswith("git could not compare the two commits")


def test_changed_shows_commits_and_files_from_git(tmp_path: Path) -> None:
    project = tmp_path / "project"
    make_repo(project, {"app/x.py": "A = 1\n"})
    green_commit = git(project, "rev-parse", "HEAD").strip()
    (project / "app" / "x.py").write_text("A = 2\n", encoding="utf-8")
    (project / "app" / "new_file.py").write_text("B = 1\n", encoding="utf-8")
    git(project, "add", "--", "app")
    git(project, "commit", "-q", "-m", "Change the value \x1b[31mof A")
    red_commit = git(project, "rev-parse", "HEAD").strip()
    with Store.open(tmp_path / "qa.sqlite") as store:
        add_run(store, commit=green_commit, results=[result("t")])
        add_run(store, commit=red_commit, results=[result("t", FAILED)])
        context = Context(store=store, project="demo", project_dir=project, index_path=tmp_path / "none.sqlite")
        answer = recipes.changed(context)
    assert answer.notes == []
    commits, files = answer.evidence[-2], answer.evidence[-1]
    assert commits.source == f"git, commit {green_commit[:10]} to {red_commit[:10]}, commits"
    assert "Change the value" in commits.text and "\x1b" not in commits.text
    assert "app/x.py" in files.text and "app/new_file.py" in files.text and "2 files changed" in files.text


def test_changed_when_nothing_or_nothing_known_changed(ctx: Context) -> None:
    store = ctx.store
    red_only = add_run(store, results=[result("t", FAILED)])
    assert _texts(recipes.changed(ctx, red_only))[-1] == "There is no earlier green run of this project in the store."
    green = add_run(store, commit=COMMIT_A, results=[result("t")])
    assert "it is green" in _texts(recipes.changed(ctx, green))[0]
    same_commit = add_run(store, commit=COMMIT_A, results=[result("t", FAILED)])
    answer = recipes.changed(ctx, same_commit)
    assert answer.notes == []  # git is not asked when the commit is the same
    assert _texts(answer)[-1] == "Both runs tested the same commit. So the code did not change between them."
    missing = add_run(store, commit=COMMIT_B, results=[result("other", FAILED)])
    assert f"1 test(s) of run {green} are not in run {missing}: {test_id('t')}" in _texts(recipes.changed(ctx, missing))


# ---- flaky, coverage, slowest, not tested ----------------------------------


def test_flaky_counts_over_the_last_runs(ctx: Context, runs: tuple[int, int]) -> None:
    answer = recipes.flaky(ctx)
    assert _texts(answer) == [
        "2 finished run(s) were checked (run 1 to run 2).",
        f"{test_id('flake')} was flaky in 1 of these runs. The last time was run 2.",
    ]
    only_newest = Context(store=ctx.store, project="other", project_dir=ctx.project_dir, index_path=ctx.index_path)
    assert _texts(recipes.flaky(only_newest, runs=5)) == [
        "1 finished run(s) were checked (run 3 to run 3). No test was flaky in them."
    ]


def test_coverage_gaps_lists_the_biggest_gap_first(ctx: Context, runs: tuple[int, int]) -> None:
    answer = recipes.coverage_gaps(ctx)
    assert _texts(answer) == [
        "2 file(s): the tests ran 45 of 110 lines (40.9%).",
        "app/big.py: 60 of 100 lines were not run (40.0% covered).",
        "app/x.py: 5 of 10 lines were not run (50.0% covered).",
    ]
    assert _texts(recipes.coverage_gaps(ctx, path="./app/x"))[1:] == [
        "app/x.py: 5 of 10 lines were not run (50.0% covered)."
    ]
    short = recipes.coverage_gaps(ctx, top=1)
    assert len(short.evidence) == 2 and short.notes == ["1 more file(s) have gaps. Use --top to see more."]
    # In run 1 the file lib/z.py is fully covered: it is counted, but it is not a gap.
    first = _texts(recipes.coverage_gaps(ctx, run_id=runs[0]))
    assert first[0].startswith("3 file(s)") and not any("lib/z.py" in text for text in first)
    assert _texts(recipes.coverage_gaps(ctx, path="lib", run_id=runs[0]))[1] == "No file has a line that the tests did not run."


def test_coverage_gaps_without_numbers_says_so(ctx: Context, runs: tuple[int, int]) -> None:
    no_path = recipes.coverage_gaps(ctx, path="nothing/here")
    assert no_path.evidence == [] and "no file path starts with nothing/here" in no_path.notes[0]
    not_measured = recipes.coverage_gaps(ctx, run_id=add_run(ctx.store, results=[result("t")]))
    assert not_measured.evidence == [] and "coverage was not measured" in not_measured.notes[0]
    text = render_answer(not_measured)
    assert recipes.NO_EVIDENCE in text and recipes.EVIDENCE_ONLY not in text


def test_slowest_and_not_tested(ctx: Context, runs: tuple[int, int]) -> None:
    slow = _texts(recipes.slowest(ctx, top=2))
    assert slow == [
        "5 tests took 4.400 seconds together.",
        f"{test_id('slow')}: 3.000 seconds (passed).",
        f"{test_id('ok')}: 0.500 seconds (passed).",
    ]
    assert _texts(recipes.not_tested(ctx)) == ["dependency scan: osv-scanner is not installed in the sandbox."]
    assert _texts(recipes.not_tested(ctx, runs[0])) == [
        'Run 1 has no "not tested" entry. Everything that was planned was run.'
    ]
    empty_run = add_run(ctx.store)
    no_tests = recipes.slowest(ctx, run_id=empty_run)
    assert no_tests.evidence == [] and no_tests.notes == [f"Run {empty_run} has no test results."]


# ---- findings --------------------------------------------------------------


def test_findings_are_in_review_order_and_a_secret_shows_no_text(ctx: Context, runs: tuple[int, int]) -> None:
    answer = recipes.findings(ctx)
    assert answer.evidence[0].text == "Run 2 saw 5 finding(s). 5 wait for your decision. 5 match this question."
    order = [item.source.rsplit(" ", 1)[-1] for item in answer.evidence[1:]]
    expected = [test_id("x"), "secret-rule", "sast-high", "sast-low", test_id("flake")]
    assert order == [fingerprint(name)[:8] for name in expected]
    assert "Reproduced failure (reproduced)" in answer.evidence[1].text
    assert SECRET_MESSAGE not in _all(answer) and "sk_live" not in render_answer(answer)


def test_findings_can_be_filtered_and_decided_ones_are_left_out(ctx: Context, runs: tuple[int, int]) -> None:
    high = recipes.findings(ctx, severity=Severity.HIGH)
    assert len(high.evidence) == 2 and "sast-high" in high.evidence[1].text
    flaky = recipes.findings(ctx, kind=FindingKind.FLAKY_TEST)
    assert len(flaky.evidence) == 2 and "Flaky test" in flaky.evidence[1].text
    ctx.store.add_review_decision("demo", fingerprint("sast-low"), ReviewChoice.REJECT, "intended")
    ctx.store.add_review_decision("demo", fingerprint("sast-high"), ReviewChoice.LATER)
    open_only = recipes.findings(ctx)
    assert open_only.evidence[0].text == "Run 2 saw 5 finding(s). 4 wait for your decision. 4 match this question."
    assert "sast-low" not in _all(open_only)
    assert "sast-high" in open_only.evidence[-1].text  # "later" moves it to the end, like in the review list
    everything = _all(recipes.findings(ctx, include_decided=True))
    assert "sast-low" in everything and "Your decision: reject (intended)" in everything


def test_long_answers_are_cut_and_say_so(ctx: Context) -> None:
    add_run(ctx.store, findings=[finding(f"rule-{number:02}") for number in range(30)])
    answer = recipes.findings(ctx, top=30)
    assert len(answer.evidence) == recipes.MAX_EVIDENCE
    assert answer.notes == ["11 more piece(s) of evidence were left out to keep this short."]
    limited = recipes.findings(ctx, top=3)
    assert len(limited.evidence) == 4 and limited.notes == ["27 more finding(s) match. Use --top to see more."]


# ---- code ------------------------------------------------------------------


def test_code_finds_a_function_by_name_and_by_words(ctx: Context, runs: tuple[int, int], tmp_path: Path) -> None:
    _index(ctx, tmp_path, COMMIT_B)
    answer = recipes.code(ctx, "compute")
    assert answer.question == 'Where is "compute" in the code?'
    assert answer.evidence[0].source == "repo map, functions and classes with this name"
    assert answer.evidence[0].text == "function compute in app/x.py line 1: def compute(a, b):"
    assert answer.evidence[1].source == "app/x.py lines 1-2 (compute), code"
    assert answer.evidence[1].text == "def compute(a, b):\n    return a - b"
    sources = [item.source for item in answer.evidence]
    assert len(sources) == len(set(sources))  # a piece is shown only once
    assert "app/x.py lines 5-6 (other), code" in sources  # found by the word in its text
    assert answer.notes == [f"The code index is for commit {COMMIT_B[:10]}: 1 files, 2 functions and classes."]
    assert recipes.code(ctx, "word_that_is_nowhere").evidence == []


def test_code_refuses_an_index_that_is_missing_or_for_another_commit(
    ctx: Context, runs: tuple[int, int], tmp_path: Path
) -> None:
    with pytest.raises(AskError, match='There is no code index yet. Use "qa run" again'):
        recipes.code(ctx, "compute")
    _index(ctx, tmp_path, COMMIT_A)
    with pytest.raises(AskError, match=f"The code index is for commit {COMMIT_A[:10]}, but run 2 tested commit"):
        recipes.code(ctx, "compute")
    for nothing in ("", "  ", "? !", "a b"):
        with pytest.raises(AskError, match="Give one or more words"):
            recipes.code(ctx, nothing)


# ---- text ------------------------------------------------------------------


def test_the_answer_text_has_labels_and_is_safe_for_a_terminal(ctx: Context) -> None:
    evil = "bad \x1b[2J\x07 value‮"
    add_run(ctx.store, results=[result("evil", FAILED, 0.1, "Value\x1bError", evil, "app/x.py:f\x1b[0m")])
    text = render_answer(recipes.why_failed(ctx, test_id("evil")))
    assert text.startswith(f"Question: Why did the test {test_id('evil')} fail?\n\n[S1] run 1, test result\n")
    assert "     Message: bad [2J value" in text
    for forbidden in ("\x1b", "\x07", "‮"):
        assert forbidden not in text
    assert text.endswith(recipes.EVIDENCE_ONLY + "\n")


def test_every_recipe_name_has_a_question() -> None:
    functions = {name.replace("-", "_") for name in recipes.RECIPES}
    assert functions == {"summary", "why_failed", "changed", "flaky", "coverage_gaps", "findings", "slowest", "not_tested", "code"}
    assert all(callable(getattr(recipes, name)) for name in functions)
