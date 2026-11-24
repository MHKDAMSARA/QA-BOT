"""Tests for the store methods of Phase 2: run history and review decisions."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from qa.models import CoverageFile, NotTested, ReviewChoice, RunStatus, TestOutcome
from qa.store import Store
from tests.history_helpers import add_run, finding, fingerprint, result, test_id

FLAKY = TestOutcome.FLAKY
FAILED = TestOutcome.FAILED


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store.open(tmp_path / "qa.sqlite") as opened:
        yield opened


# ---- history ---------------------------------------------------------------


def test_runs_of_project_gives_finished_runs_newest_first(store: Store) -> None:
    first = add_run(store)
    add_run(store, status=RunStatus.FAILED)
    second = add_run(store)
    add_run(store, project="other")
    add_run(store, status=RunStatus.RUNNING)
    assert [run.id for run in store.runs_of_project("demo")] == [second, first]
    assert [run.id for run in store.runs_of_project("demo", limit=1)] == [second]
    assert store.runs_of_project("demo", limit=0) == []
    assert store.runs_of_project("unknown") == []


def test_coverage_and_not_tested_of_a_run(store: Store) -> None:
    files = [CoverageFile(path="b.py", lines_valid=10, lines_covered=4), CoverageFile(path="a.py", lines_valid=2, lines_covered=2)]
    notes = [NotTested(area="zz scan", reason="second"), NotTested(area="aa scan", reason="first")]
    run_id = add_run(store, coverage=files, not_tested=notes)
    other = add_run(store)
    assert [(f.path, f.lines_valid, f.lines_covered) for f in store.coverage_for_run(run_id)] == [
        ("a.py", 2, 2),
        ("b.py", 10, 4),
    ]
    assert store.not_tested_for_run(run_id) == notes  # in the order they were stored
    assert store.coverage_for_run(other) == [] and store.not_tested_for_run(other) == []
    with pytest.raises(KeyError):
        store.coverage_for_run(999)
    with pytest.raises(KeyError):
        store.not_tested_for_run(999)


def test_test_history_is_per_project_and_newest_first(store: Store) -> None:
    run_1 = add_run(store, results=[result("t")])
    run_2 = add_run(store, results=[result("t", FAILED, message="boom")])
    add_run(store, results=[result("t")], status=RunStatus.RUNNING)  # not finished: not history
    add_run(store, project="other", results=[result("t", FAILED)])
    run_5 = add_run(store, results=[result("t", FLAKY), result("another")])
    history = store.test_history("demo", test_id("t"))
    assert [(run.id, test.outcome) for run, test in history] == [
        (run_5, FLAKY),
        (run_2, FAILED),
        (run_1, TestOutcome.PASSED),
    ]
    assert history[1][1].message == "boom"
    assert len(store.test_history("demo", test_id("t"), limit=2)) == 2
    assert store.test_history("demo", test_id("never_ran")) == []


def test_flaky_tests_counts_only_the_newest_runs(store: Store) -> None:
    add_run(store, results=[result("a", FLAKY)])  # outside the window of 3 runs
    add_run(store, results=[result("a", FLAKY), result("b")])
    run_3 = add_run(store, results=[result("a"), result("b", FLAKY), result("c", FAILED)])
    run_4 = add_run(store, results=[result("a", FLAKY), result("b")])
    add_run(store, project="other", results=[result("z", FLAKY)])
    flaky = store.flaky_tests("demo", runs=3)
    assert [(t.test_id, t.times_flaky, t.last_run_id) for t in flaky] == [
        (test_id("a"), 2, run_4),
        (test_id("b"), 1, run_3),
    ]
    assert store.flaky_tests("demo", runs=10)[0].times_flaky == 3
    assert store.flaky_tests("demo", runs=0) == []


def test_green_means_tests_ran_fully_and_none_failed(store: Store) -> None:
    all_passed = add_run(store, results=[result("a"), result("b")])
    one_failed = add_run(store, results=[result("a"), result("b", FAILED)])
    one_error = add_run(store, results=[result("a", TestOutcome.ERROR)])
    passed_and_flaky = add_run(store, results=[result("a"), result("b", FLAKY), result("c", TestOutcome.SKIPPED)])
    no_tests = add_run(store)
    not_complete = add_run(store, results=[result("a")], not_tested=[NotTested(area="tests", reason="stopped early")])
    pipeline_failed = add_run(store, results=[result("a")], status=RunStatus.FAILED)
    other_scan_missing = add_run(store, results=[result("a")], not_tested=[NotTested(area="code scan", reason="x")])
    green = {
        all_passed: True,
        one_failed: False,
        one_error: False,
        passed_and_flaky: True,
        no_tests: False,
        not_complete: False,
        pipeline_failed: False,
        other_scan_missing: True,  # only missing TEST results make a run not green
    }
    assert {run_id: store.is_green(run_id) for run_id in green} == green
    with pytest.raises(KeyError):
        store.is_green(999)


def test_last_green_run_is_the_newest_green_run_before(store: Store) -> None:
    assert store.last_green_run(add_run(store, results=[result("a", FAILED)])) is None
    green_1 = add_run(store, results=[result("a")])
    add_run(store, project="other", results=[result("a")])  # green, but another project
    green_2 = add_run(store, results=[result("a")])
    red = add_run(store, results=[result("a", FAILED)])
    last = add_run(store, results=[result("a", FAILED)])
    found = store.last_green_run(last)
    assert found is not None and found.id == green_2
    assert store.last_green_run(red).id == green_2  # type: ignore[union-attr]
    assert store.last_green_run(green_2).id == green_1  # type: ignore[union-attr]  # never the run itself
    with pytest.raises(KeyError):
        store.last_green_run(999)


# ---- review decisions ------------------------------------------------------


def test_the_newest_decision_counts_and_nothing_is_deleted(store: Store) -> None:
    run_id = add_run(store, findings=[finding("one"), finding("two")])
    assert store.review_decisions("demo") == {}
    store.add_review_decision("demo", fingerprint("one"), ReviewChoice.LATER)
    store.add_review_decision("demo", fingerprint("one"), ReviewChoice.REJECT, "duplicate")
    store.add_review_decision("demo", fingerprint("two"), ReviewChoice.ACCEPT)
    decisions = store.review_decisions("demo")
    assert set(decisions) == {fingerprint("one"), fingerprint("two")}
    one = decisions[fingerprint("one")]
    assert (one.decision, one.reason) == (ReviewChoice.REJECT, "duplicate")
    assert one.decided_at.endswith("Z")
    assert decisions[fingerprint("two")].decision is ReviewChoice.ACCEPT
    # A decision never removes a finding from the store or from the run.
    assert len(store.findings_for_run(run_id)) == 2
    assert store.build_report(run_id).counts.findings_total == 2


def test_a_decision_needs_a_known_finding_and_a_known_choice(store: Store) -> None:
    add_run(store, findings=[finding("one")])
    add_run(store, project="other", findings=[finding("elsewhere")])
    with pytest.raises(KeyError):
        store.add_review_decision("demo", fingerprint("no such finding"), ReviewChoice.ACCEPT)
    with pytest.raises(KeyError):  # the finding belongs to another project
        store.add_review_decision("demo", fingerprint("elsewhere"), ReviewChoice.ACCEPT)
    with pytest.raises(ValueError):
        store.add_review_decision("demo", fingerprint("one"), "maybe")  # type: ignore[arg-type]
    assert store.review_decisions("demo") == {}
    store.add_review_decision("other", fingerprint("elsewhere"), ReviewChoice.ACCEPT)
    assert store.review_decisions("demo") == {}  # decisions are per project
    assert list(store.review_decisions("other")) == [fingerprint("elsewhere")]
