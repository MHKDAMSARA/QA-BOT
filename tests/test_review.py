"""Tests for qa.review: order, limit, decisions, safe text."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from qa import review
from qa.models import FindingKind, ProofLevel, ReviewChoice, Severity
from qa.review import ReviewError, build_list, decide, find_item, load_items, render_item, render_list
from qa.store import Store
from tests.history_helpers import add_run, finding, fingerprint

SECRET_MESSAGE = "found the key abc123xyz"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store.open(tmp_path / "qa.sqlite") as opened:
        yield opened


@pytest.fixture
def run_id(store: Store) -> int:
    """An old run, and a last run with five findings."""
    add_run(store, findings=[finding("old-high", severity=Severity.HIGH), finding("gone", severity=Severity.CRITICAL)])
    return add_run(
        store,
        findings=[
            finding("low", severity=Severity.LOW),
            finding("old-high", severity=Severity.HIGH),
            finding("new-high", severity=Severity.HIGH),
            finding("secret", kind=FindingKind.SECRET, severity=Severity.CRITICAL, message=SECRET_MESSAGE),
            finding("reproduced", kind=FindingKind.TEST_FAILURE, proof=ProofLevel.REPRODUCED),
        ],
    )


def _names(store: Store, limit: int = 100) -> list[str]:
    return [item.finding.rule_id for item in build_list(store, "demo", limit).items]


def _short(name: str) -> str:
    return fingerprint(name)[: review.MIN_ID_LENGTH]


def _decisions_in_audit(store: Store) -> list[dict]:
    return [entry.detail for entry in store.audit_entries(500) if entry.action == "review.decision"]


# ---- the list --------------------------------------------------------------


def test_order_is_proof_then_severity_then_newest(store: Store, run_id: int) -> None:
    # "reproduced" has no severity at all, but the highest proof: it comes first.
    # The two "high" findings: the one that was first seen in the newer run comes first.
    assert _names(store) == ["reproduced", "secret", "new-high", "old-high", "low"]


def test_only_the_last_finished_run_is_reviewed(store: Store, run_id: int) -> None:
    review_list = build_list(store, "demo")
    assert review_list.run.id == run_id
    assert "gone" not in _names(store)  # it was only in the older run
    with pytest.raises(ReviewError, match="No finding of the last run"):
        find_item(store, "demo", _short("gone"))


def test_the_limit_counts_what_waits_and_drops_nothing(store: Store, run_id: int) -> None:
    short = build_list(store, "demo", limit=2)
    assert [item.finding.rule_id for item in short.items] == ["reproduced", "secret"]
    assert (short.open_total, short.waiting, short.decided) == (5, 3, 0)
    assert "3 more item(s) are waiting" in render_list(short)
    everything = build_list(store, "demo", limit=100)
    assert (len(everything.items), everything.waiting) == (5, 0)
    assert "waiting" not in render_list(everything)


def test_no_finished_run_gives_one_sentence(store: Store) -> None:
    with pytest.raises(ReviewError, match='Use "qa run" first'):
        build_list(store, "demo")


def test_a_run_without_findings_has_nothing_to_review(store: Store) -> None:
    add_run(store)
    review_list = build_list(store, "demo")
    assert (review_list.items, review_list.open_total) == ([], 0)
    text = render_list(review_list)
    assert "Nothing waits for your decision." in text and "Decide with" not in text


# ---- decisions -------------------------------------------------------------


def test_accept_confirms_the_finding_and_is_written_to_the_audit_log(store: Store, run_id: int) -> None:
    item = decide(store, "demo", _short("new-high"), ReviewChoice.ACCEPT)
    assert item.finding.proof_level is ProofLevel.CONFIRMED
    assert item.decision is not None and item.decision.decision is ReviewChoice.ACCEPT
    assert not item.is_open
    review_list = build_list(store, "demo")
    assert (review_list.open_total, review_list.decided) == (4, 1)
    assert "new-high" not in _names(store)
    assert len(store.findings_for_run(run_id)) == 5  # the finding itself stays
    assert _decisions_in_audit(store) == [
        {"project": "demo", "finding": fingerprint("new-high"), "decision": "accept", "reason": ""}
    ]
    assert store.audit_entries(1)[0].actor == "user"
    assert "Bug (confirmed by you)" in render_item(item)


def test_reject_needs_a_reason_from_the_fixed_list(store: Store, run_id: int) -> None:
    for reason in ("", "because", "Duplicate"):
        with pytest.raises(ReviewError, match="give one of these reasons"):
            decide(store, "demo", _short("low"), ReviewChoice.REJECT, reason)
    assert store.review_decisions("demo") == {} and _decisions_in_audit(store) == []

    item = decide(store, "demo", _short("low"), ReviewChoice.REJECT, "duplicate")
    assert item.decision is not None and (item.decision.decision, item.decision.reason) == (ReviewChoice.REJECT, "duplicate")
    assert item.finding.proof_level is ProofLevel.TOOL_REPORTED  # a reject does not change the proof level
    assert "low" not in _names(store)
    assert "low" in [f.rule_id for f in store.findings_for_run(run_id)]  # rejected, not deleted
    assert "Your decision: reject (duplicate)" in render_item(item)


def test_later_keeps_the_item_open_at_the_end(store: Store, run_id: int) -> None:
    item = decide(store, "demo", _short("reproduced"), ReviewChoice.LATER, "this reason is ignored")
    assert item.is_open and item.decision is not None and item.decision.reason == ""
    assert _names(store) == ["secret", "new-high", "old-high", "low", "reproduced"]
    review_list = build_list(store, "demo")
    assert (review_list.open_total, review_list.decided) == (5, 0)
    assert "[you said: later]" in render_list(review_list)


def test_the_newest_decision_counts(store: Store, run_id: int) -> None:
    decide(store, "demo", _short("low"), ReviewChoice.REJECT, "wont-fix")
    assert "low" not in _names(store)
    decide(store, "demo", _short("low"), ReviewChoice.LATER)  # the item can be found again after a decision
    assert "low" in _names(store)
    assert len(_decisions_in_audit(store)) == 2  # both decisions stay in the audit log


# ---- item IDs --------------------------------------------------------------


def test_item_id_must_be_long_enough_and_name_one_finding(store: Store) -> None:
    twin_1 = "aaaaaaaa" + "1" * 24
    twin_2 = "aaaaaaaa" + "2" * 24
    add_run(store, findings=[finding("first twin", fingerprint=twin_1), finding("second twin", fingerprint=twin_2), finding("alone")])
    ids = {item.finding.rule_id: item.item_id for item in load_items(store, "demo")[1]}
    # Two fingerprints start the same way: their IDs get one more character.
    assert ids == {"first twin": "aaaaaaaa1", "second twin": "aaaaaaaa2", "alone": fingerprint("alone")[:8]}
    assert find_item(store, "demo", "AAAAAAAA1 ").finding.rule_id == "first twin"  # case and spaces do not matter
    assert find_item(store, "demo", twin_2).finding.rule_id == "second twin"  # the full fingerprint works too
    with pytest.raises(ReviewError, match="2 findings have an ID that starts with aaaaaaaa"):
        find_item(store, "demo", "aaaaaaaa")
    for bad in ("", "abc", "aaaaaaa", "zzzzzzzz", "aaaaaaaa; DROP", "../../etc"):
        with pytest.raises(ReviewError, match="An item ID has 8 or more characters"):
            find_item(store, "demo", bad)
    with pytest.raises(ReviewError, match="No finding of the last run"):
        decide(store, "demo", "00000000", ReviewChoice.ACCEPT)
    assert store.review_decisions("demo") == {}


# ---- text ------------------------------------------------------------------


def test_text_from_a_finding_cannot_change_the_terminal_or_the_layout(store: Store) -> None:
    evil = "\x1b[31mred\x1b[0m\r\nSECOND LINE\x07‮"
    add_run(store, findings=[finding("evil", rule_id=f"rule{evil}", path=f"app/{evil}.py", message=f"msg {evil}", tool=f"t{evil}")])
    item = load_items(store, "demo")[1][0]
    for text in (render_list(build_list(store, "demo")), render_item(item)):
        assert "\x1b" not in text and "\x07" not in text and "\r" not in text and "‮" not in text
        assert "SECOND LINE" in text  # the words stay, on the same line as before
        assert not any(line.startswith("SECOND LINE") for line in text.splitlines())


def test_a_secret_shows_only_rule_file_and_line(store: Store, run_id: int) -> None:
    item = find_item(store, "demo", _short("secret"))
    for text in (render_list(build_list(store, "demo")), render_item(item)):
        assert SECRET_MESSAGE not in text
        assert "secret in app/x.py line 3" in text
