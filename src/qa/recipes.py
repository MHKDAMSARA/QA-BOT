"""Fixed questions about your project, answered with evidence.

This is the base of the chat (PLAN.md, section 7, Phase 2, "Chat v1"):

* There is a fixed list of question types. Each one is a "recipe".
* Code fetches the evidence for a question: rows of the store, the git
  history, pieces of the code index. Every piece gets a label: S1, S2, ...
* When there is no evidence, the code says so. Nothing is guessed.

Without a model, the answer IS the evidence. With a local model
(qa.chat), the model may pick the recipe and write a short summary that
points to the labels. The model never fetches evidence itself, and code
checks every label that it uses.

Every recipe only reads. Text from tests, scanners, git and code is
untrusted: it is made safe for the terminal before it becomes evidence.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

from qa import index
from qa.checkout import git_read, is_commit_id
from qa.models import (
    CoverageFile,
    FindingKind,
    ProofLevel,
    RunInfo,
    Severity,
    StoredFinding,
    TestOutcome,
    TestResult,
)
from qa.report import PROOF_WORDS
from qa.review import decision_words, describe, order_key
from qa.safe_text import block, one_line
from qa.store import Store

# Recipe name -> the question it answers.
RECIPES: dict[str, str] = {
    "summary": "What happened in a run?",
    "why-failed": "Why did a test fail?",
    "changed": "What changed since the last green run?",
    "flaky": "Which tests are flaky?",
    "coverage-gaps": "Where are the coverage gaps?",
    "findings": "Which findings are open?",
    "slowest": "Which tests are the slowest?",
    "not-tested": "What was not tested?",
    "code": "Where is this in the code?",
}

MAX_EVIDENCE = 20
MAX_NAMES = 15  # test names listed in one piece of evidence
GIT_LINES = 30
NO_EVIDENCE = "No evidence was found. So nothing can be said about this question."
EVIDENCE_ONLY = "This is evidence only. Add --explain to get a short summary from the local model."

_FAILED = (TestOutcome.FAILED, TestOutcome.ERROR)
_TEST_KINDS = (FindingKind.TEST_FAILURE, FindingKind.FLAKY_TEST)
_CLOSED = ("accept", "reject")


class AskError(Exception):
    """The question cannot be answered like this. The text is one simple sentence."""


class Evidence(BaseModel):
    label: str  # "S1", "S2", ...
    source: str  # where it comes from, for example "run 12, test result"
    text: str


class Answer(BaseModel):
    recipe: str
    question: str
    evidence: list[Evidence] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class Context:
    """What a recipe may read."""

    store: Store
    project: str  # the project name from qa.toml
    project_dir: Path  # the git repository of the project
    index_path: Path  # the code index file (it may not exist)


class _Pack:
    """Collects evidence, makes it safe to print, and gives it labels."""

    def __init__(self) -> None:
        self.items: list[Evidence] = []
        self.left_out = 0

    def add(self, source: str, text: str) -> None:
        if len(self.items) >= MAX_EVIDENCE:
            self.left_out += 1
            return
        label = f"S{len(self.items) + 1}"
        self.items.append(Evidence(label=label, source=one_line(source, 200), text=block(text, max_lines=60)))


def _answer(recipe: str, question: str, pack: _Pack, notes: Sequence[str] = ()) -> Answer:
    all_notes = list(notes)
    if pack.left_out:
        all_notes.append(f"{pack.left_out} more piece(s) of evidence were left out to keep this short.")
    return Answer(recipe=recipe, question=question, evidence=pack.items, notes=all_notes)


def render_answer(answer: Answer, summary_follows: bool = False) -> str:
    """The answer as plain text for the terminal.

    ``summary_follows``: a summary of the model is printed after it, so
    the last line "this is evidence only" is left out.
    """
    lines = [f"Question: {answer.question}", ""]
    if not answer.evidence:
        lines += [NO_EVIDENCE, ""]
    for item in answer.evidence:
        lines.append(f"[{item.label}] {item.source}")
        lines += [f"     {text}" for text in item.text.splitlines() or [""]]
        lines.append("")
    lines += [f"Note: {note}" for note in answer.notes]
    if answer.evidence and not summary_follows:
        lines.append(EVIDENCE_ONLY)
    return "\n".join(lines).rstrip("\n") + "\n"


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def _pick_run(ctx: Context, run_id: int | None) -> RunInfo:
    if run_id is None:
        run = ctx.store.last_run(ctx.project)
        if run is None:
            raise AskError('There is no finished run of this project yet. Use "qa run" first.')
        return run
    try:
        run = ctx.store.get_run(run_id)
    except KeyError:
        raise AskError(f"There is no run with the ID {run_id}.") from None
    if run.project != ctx.project:
        raise AskError(f"Run {run_id} belongs to another project.")
    return run


def _percent(covered: int, valid: int) -> str:
    # Rounded down, so the text never shows more coverage than there is.
    tenths = covered * 1000 // valid
    return f"{tenths // 10}.{tenths % 10}%"


def _names(test_ids: Sequence[str]) -> str:
    shown = ", ".join(one_line(test_id, 200) for test_id in test_ids[:MAX_NAMES])
    more = len(test_ids) - MAX_NAMES
    return f"{shown} (and {more} more)" if more > 0 else shown


def _hit_source(hit: index.Hit) -> str:
    name = f" ({hit.symbol})" if hit.symbol else ""
    return f"{hit.path} lines {hit.start_line}-{hit.end_line}{name}, {hit.kind}"


def _index_problem(ctx: Context, run: RunInfo) -> str:
    """Why the code index cannot be used for this run. "" if it can."""
    try:
        info = index.read_info(ctx.index_path)
    except index.CodeIndexError as err:
        return str(err)
    if info is None:
        return "There is no code index yet."
    if info.commit_sha != run.commit_sha:
        return (
            f"The code index is for commit {one_line(info.commit_sha, 64)[:10]}, "
            f"but run {run.id} tested commit {run.commit_sha[:10]}."
        )
    return ""


# --------------------------------------------------------------------------
# The recipes
# --------------------------------------------------------------------------


def summary(ctx: Context, run_id: int | None = None) -> Answer:
    run = _pick_run(ctx, run_id)
    report = ctx.store.build_report(run.id)
    counts = report.counts
    source = f"run {run.id}"
    pack = _Pack()
    pack.add(
        source,
        f"Run {run.id} of {one_line(run.project, 80)} tested commit {run.commit_sha[:10]}. "
        f"It started at {one_line(run.started_at, 30)}. Its sandbox: {one_line(run.sandbox_note, 200)}.",
    )
    pack.add(
        f"{source}, test results",
        f"{counts.tests_total} tests: {counts.tests_passed} passed, {counts.tests_failed} failed, "
        f"{counts.tests_error} with an error, {counts.tests_skipped} skipped, {counts.tests_flaky} flaky.",
    )
    if counts.lines_valid > 0:
        share = _percent(counts.lines_covered, counts.lines_valid)
        coverage = f"The tests ran {counts.lines_covered} of {counts.lines_valid} lines ({share})."
    else:
        coverage = "Coverage was not measured."
    pack.add(f"{source}, coverage", coverage)
    kinds = ", ".join(f"{number} {kind.replace('_', ' ')}" for kind, number in sorted(counts.by_kind.items()))
    pack.add(
        f"{source}, findings",
        f"{counts.findings_total} findings were seen: {counts.findings_new} new and {counts.findings_known} "
        f"known from earlier runs. {counts.findings_resolved} findings of the run before are no longer seen."
        + (f" By kind: {kinds}." if kinds else ""),
    )
    if report.not_tested:
        areas = ", ".join(one_line(item.area, 60) for item in report.not_tested)
        pack.add(f"{source}, not tested", f"{len(report.not_tested)} area(s) were not tested: {areas}.")
    else:
        pack.add(f"{source}, not tested", "Nothing that was planned was left out.")
    return _answer("summary", f"What happened in run {run.id}?", pack)


def _find_test(results: Sequence[TestResult], wanted: str, run: RunInfo) -> TestResult:
    if not wanted:
        raise AskError("Give the ID of the test, or a part of it.")
    by_id = {result.test_id: result for result in results}
    if wanted in by_id:
        return by_id[wanted]
    close = sorted(test_id for test_id in by_id if wanted in test_id)
    if len(close) == 1:
        return by_id[close[0]]
    if not close:
        raise AskError(f"Run {run.id} has no test with this ID or with this text in its ID.")
    raise AskError(f"{len(close)} tests of run {run.id} match this text. Give more of the ID. They are: {_names(close)}")


def _proof_sentence(finding: StoredFinding) -> str:
    if finding.kind is FindingKind.FLAKY_TEST:
        text = "The test failed first and passed when it was run again alone. So it is flaky."
    elif finding.proof_level is ProofLevel.REPRODUCED:
        text = "The failure was reproduced: the test failed again in the same way when it was run again alone."
    elif finding.proof_level is ProofLevel.CONFIRMED:
        text = "You confirmed this failure in the review list."
    else:
        text = "The failure was reported once. It was not reproduced."
    return f"{text} Proof level: {PROOF_WORDS[finding.proof_level]}. First seen in run {finding.first_run_id}."


def _add_frame_code(ctx: Context, run: RunInfo, top_frame: str, pack: _Pack, notes: list[str]) -> None:
    """Add the code of the function where the test failed, from the index."""
    file_path, _, function = top_frame.replace("\\", "/").rpartition(":")
    if not file_path or not function:
        return
    problem = _index_problem(ctx, run)
    if problem:
        notes.append(f"{problem} So no code is shown.")
        return
    try:
        hits = index.symbol_code(ctx.index_path, file_path, function, limit=2)
    except index.CodeIndexError as err:
        notes.append(f"{err} So no code is shown.")
        return
    for hit in hits:
        pack.add(_hit_source(hit), hit.text)


def why_failed(ctx: Context, test: str, run_id: int | None = None) -> Answer:
    run = _pick_run(ctx, run_id)
    result = _find_test(ctx.store.test_results_for_run(run.id), test.strip(), run)
    source = f"run {run.id}"
    pack = _Pack()
    notes: list[str] = []
    facts = [
        f"In run {run.id} (commit {run.commit_sha[:10]}) the test {one_line(result.test_id, 300)} "
        f"had the outcome: {result.outcome.value}."
    ]
    if result.exception_type:
        facts.append(f"Error type: {one_line(result.exception_type, 80)}")
    if result.message:
        facts.append(f"Message: {one_line(result.message, 400)}")
    if result.top_frame:
        facts.append(f"Place in the code of the project: {one_line(result.top_frame, 200)}")
    pack.add(f"{source}, test result", "\n".join(facts))
    if result.outcome in (TestOutcome.PASSED, TestOutcome.SKIPPED):
        notes.append("The test did not fail in this run.")
    for finding in ctx.store.findings_for_run(run.id):
        if finding.kind in _TEST_KINDS and finding.rule_id == result.test_id:
            pack.add(f"{source}, finding {finding.fingerprint[:8]}", _proof_sentence(finding))
    history = ctx.store.test_history(ctx.project, result.test_id, limit=6)
    earlier = [(old_run, old) for old_run, old in history if old_run.id < run.id][:5]
    if earlier:
        parts = [f"run {old_run.id} (commit {old_run.commit_sha[:10]}): {old.outcome.value}" for old_run, old in earlier]
        pack.add("earlier runs, newest first", "; ".join(parts) + ".")
    else:
        pack.add("earlier runs", "No earlier finished run has this test.")
    if result.top_frame:
        _add_frame_code(ctx, run, result.top_frame, pack, notes)
    return _answer("why-failed", f"Why did the test {one_line(result.test_id, 200)} fail?", pack, notes)


def _add_git_changes(ctx: Context, green: RunInfo, run: RunInfo, pack: _Pack, notes: list[str]) -> None:
    if not (is_commit_id(green.commit_sha) and is_commit_id(run.commit_sha)):
        notes.append("A commit ID in the store is not valid, so git was not asked.")
        return
    span = f"{green.commit_sha}..{run.commit_sha}"
    log = git_read(ctx.project_dir, ["log", "--oneline", "--no-color", "--no-decorate", "-n", str(GIT_LINES), span])
    stat = git_read(ctx.project_dir, ["diff", "--stat", "--no-color", "--no-ext-diff", "--no-textconv", span])
    if log is None or stat is None:
        notes.append(
            f"git could not compare the two commits in {one_line(str(ctx.project_dir), 200)}. "
            "Maybe one of them is not in this repository."
        )
        return
    source = f"git, commit {green.commit_sha[:10]} to {run.commit_sha[:10]}"
    pack.add(f"{source}, commits", block(log, max_lines=GIT_LINES) or "No commit lies between them.")
    pack.add(f"{source}, changed files", block(stat, max_lines=GIT_LINES) or "No file is different.")


def changed(ctx: Context, run_id: int | None = None) -> Answer:
    run = _pick_run(ctx, run_id)
    pack = _Pack()
    notes: list[str] = []
    if ctx.store.is_green(run.id):
        state = "All its tests passed: it is green."
    else:
        state = "It is not green: a test failed, or the tests did not run fully."
    pack.add(f"run {run.id}", f"Run {run.id} tested commit {run.commit_sha[:10]}. {state}")
    green = ctx.store.last_green_run(run.id)
    if green is None:
        pack.add("store", "There is no earlier green run of this project in the store.")
        return _answer("changed", f"What changed between the last green run and run {run.id}?", pack, notes)
    pack.add(
        f"run {green.id}",
        f"The last green run before it is run {green.id}. It tested commit {green.commit_sha[:10]} "
        f"and started at {one_line(green.started_at, 30)}.",
    )
    before = {result.test_id: result.outcome for result in ctx.store.test_results_for_run(green.id)}
    now = {result.test_id: result.outcome for result in ctx.store.test_results_for_run(run.id)}
    broke = sorted(t for t, outcome in now.items() if outcome in _FAILED and before.get(t) is TestOutcome.PASSED)
    new_and_failing = sorted(t for t, outcome in now.items() if outcome in _FAILED and t not in before)
    gone = sorted(t for t in before if t not in now)
    tests = f"run {green.id} and run {run.id}, test results"
    if broke:
        pack.add(tests, f"{len(broke)} test(s) passed in run {green.id} and fail now: {_names(broke)}")
    if new_and_failing:
        pack.add(tests, f"{len(new_and_failing)} failing test(s) were not in run {green.id}: {_names(new_and_failing)}")
    if gone:
        pack.add(tests, f"{len(gone)} test(s) of run {green.id} are not in run {run.id}: {_names(gone)}")
    if not (broke or new_and_failing or gone):
        pack.add(tests, "No test went from passed to failed, and no test is missing.")
    if green.commit_sha == run.commit_sha:
        pack.add("store", "Both runs tested the same commit. So the code did not change between them.")
    else:
        _add_git_changes(ctx, green, run, pack, notes)
    return _answer("changed", f"What changed between the last green run and run {run.id}?", pack, notes)


def flaky(ctx: Context, runs: int = 20) -> Answer:
    looked_at = ctx.store.runs_of_project(ctx.project, max(1, runs))
    if not looked_at:
        raise AskError('There is no finished run of this project yet. Use "qa run" first.')
    tests = ctx.store.flaky_tests(ctx.project, max(1, runs))
    pack = _Pack()
    span = f"run {looked_at[-1].id} to run {looked_at[0].id}"
    text = f"{len(looked_at)} finished run(s) were checked ({span})."
    pack.add("store, test results", text if tests else f"{text} No test was flaky in them.")
    for test in tests:
        pack.add(
            "store, test results",
            f"{one_line(test.test_id, 300)} was flaky in {test.times_flaky} of these runs. "
            f"The last time was run {test.last_run_id}.",
        )
    return _answer("flaky", f"Which tests were flaky in the last {len(looked_at)} run(s)?", pack)


def _gap(file: CoverageFile) -> int:
    return max(0, file.lines_valid - file.lines_covered)


def coverage_gaps(ctx: Context, path: str = "", top: int = 10, run_id: int | None = None) -> Answer:
    run = _pick_run(ctx, run_id)
    prefix = path.strip().replace("\\", "/")
    while prefix.startswith("./"):
        prefix = prefix[2:]
    prefix = prefix.lstrip("/")
    question = f"Where are the coverage gaps in run {run.id}?"
    files = [file for file in ctx.store.coverage_for_run(run.id) if file.path.startswith(prefix)]
    pack = _Pack()
    notes: list[str] = []
    if not files:
        reason = f"no file path starts with {one_line(prefix, 100)}" if prefix else "coverage was not measured"
        notes.append(f"Run {run.id} has no coverage numbers for this question: {reason}.")
        return _answer("coverage-gaps", question, pack, notes)
    valid = sum(file.lines_valid for file in files)
    covered = sum(file.lines_covered for file in files)
    share = _percent(covered, valid) if valid > 0 else "0.0%"
    source = f"run {run.id}, coverage"
    pack.add(source, f"{len(files)} file(s): the tests ran {covered} of {valid} lines ({share}).")
    worst = sorted((file for file in files if _gap(file) > 0), key=lambda file: (-_gap(file), file.path))
    if not worst:
        pack.add(source, "No file has a line that the tests did not run.")
    for file in worst[: max(1, top)]:
        pack.add(
            source,
            f"{one_line(file.path, 200)}: {_gap(file)} of {file.lines_valid} lines were not run "
            f"({_percent(file.lines_covered, file.lines_valid)} covered).",
        )
    if len(worst) > max(1, top):
        notes.append(f"{len(worst) - max(1, top)} more file(s) have gaps. Use --top to see more.")
    return _answer("coverage-gaps", question, pack, notes)


def findings(
    ctx: Context,
    severity: Severity | None = None,
    kind: FindingKind | None = None,
    include_decided: bool = False,
    top: int = 15,
    run_id: int | None = None,
) -> Answer:
    run = _pick_run(ctx, run_id)
    decisions = ctx.store.review_decisions(ctx.project)
    seen = ctx.store.findings_for_run(run.id)

    def is_open(finding: StoredFinding) -> bool:
        decision = decisions.get(finding.fingerprint)
        return decision is None or decision.decision.value not in _CLOSED

    picked = [
        finding
        for finding in seen
        if (severity is None or finding.severity is severity)
        and (kind is None or finding.kind is kind)
        and (include_decided or is_open(finding))
    ]
    picked.sort(key=lambda finding: order_key(finding, decisions.get(finding.fingerprint)))
    source = f"run {run.id}"
    pack = _Pack()
    notes: list[str] = []
    open_total = sum(1 for finding in seen if is_open(finding))
    pack.add(
        f"{source}, findings",
        f"Run {run.id} saw {len(seen)} finding(s). {open_total} wait for your decision. "
        f"{len(picked)} match this question.",
    )
    for finding in picked[: max(1, top)]:
        text = ". ".join(describe(finding))
        decision = decisions.get(finding.fingerprint)
        if decision is not None:
            text += f" {decision_words(decision)}"
        pack.add(f"{source}, finding {finding.fingerprint[:8]}", text)
    if len(picked) > max(1, top):
        notes.append(f"{len(picked) - max(1, top)} more finding(s) match. Use --top to see more.")
    return _answer("findings", f"Which findings of run {run.id} are open?", pack, notes)


def slowest(ctx: Context, top: int = 10, run_id: int | None = None) -> Answer:
    run = _pick_run(ctx, run_id)
    results = sorted(ctx.store.test_results_for_run(run.id), key=lambda result: (-result.duration_s, result.test_id))
    pack = _Pack()
    notes: list[str] = []
    if not results:
        notes.append(f"Run {run.id} has no test results.")
    else:
        total = sum(result.duration_s for result in results)
        pack.add(f"run {run.id}, test results", f"{len(results)} tests took {total:.3f} seconds together.")
    for result in results[: max(1, top)]:
        pack.add(
            f"run {run.id}, test results",
            f"{one_line(result.test_id, 300)}: {result.duration_s:.3f} seconds ({result.outcome.value}).",
        )
    return _answer("slowest", f"Which tests of run {run.id} are the slowest?", pack, notes)


def not_tested(ctx: Context, run_id: int | None = None) -> Answer:
    run = _pick_run(ctx, run_id)
    items = ctx.store.not_tested_for_run(run.id)
    pack = _Pack()
    if not items:
        pack.add(f"run {run.id}", f'Run {run.id} has no "not tested" entry. Everything that was planned was run.')
    for item in items:
        pack.add(f"run {run.id}, not tested", f"{one_line(item.area, 80)}: {one_line(item.reason, 400)}")
    return _answer("not-tested", f"What was not tested in run {run.id}?", pack)


def about_finding(ctx: Context, finding: StoredFinding, run_id: int | None = None) -> Answer:
    """The evidence for one finding: what the tool reported, other findings
    of the same rule, and the code at that place.

    This is not a question of the fixed list. The labels of the model use it."""
    run = _pick_run(ctx, run_id)
    short = finding.fingerprint[:8]
    pack = _Pack()
    notes: list[str] = []
    pack.add(
        f"run {run.id}, finding {short}",
        "\n".join([*describe(finding), f"First seen in run {finding.first_run_id}."]),
    )
    same = [
        other
        for other in ctx.store.findings_for_run(run.id)
        if other.fingerprint != finding.fingerprint and other.tool == finding.tool and other.rule_id == finding.rule_id
    ]
    if same:
        places = ", ".join(
            one_line(other.path, 120) + (f" line {other.line}" if other.line is not None else "")
            for other in same[:MAX_NAMES]
        )
        pack.add(f"run {run.id}, findings", f"The same rule reports {len(same)} more finding(s) in this run: {places}.")
    # For a secret, no code is shown: that line is the place of the secret.
    if finding.kind is not FindingKind.SECRET and finding.path and finding.line is not None:
        problem = _index_problem(ctx, run)
        if problem:
            notes.append(f"{problem} So no code is shown.")
        else:
            try:
                for hit in index.code_at(ctx.index_path, finding.path.replace("\\", "/"), finding.line):
                    pack.add(_hit_source(hit), hit.text)
            except index.CodeIndexError as err:
                notes.append(f"{err} So no code is shown.")
    return _answer("finding", f"What does the finding {short} say?", pack, notes)


def code(ctx: Context, words: str, top: int = 6, run_id: int | None = None) -> Answer:
    query = words.strip()
    if not index.match_query(query):
        raise AskError("Give one or more words to search for. A word needs 2 or more characters.")
    run = _pick_run(ctx, run_id)
    problem = _index_problem(ctx, run)
    if problem:
        raise AskError(f'{problem} Use "qa run" again, then ask again.')
    pack = _Pack()
    shown: set[tuple[str, int]] = set()

    def add(hit: index.Hit) -> None:
        if (hit.path, hit.start_line) not in shown:
            shown.add((hit.path, hit.start_line))
            pack.add(_hit_source(hit), hit.text)

    try:
        symbols: list[index.Symbol] = []
        for word in query.split()[:4]:
            symbols += index.find_symbols(ctx.index_path, word.strip("()"), limit=5)
        if symbols:
            lines = [f"{s.kind} {s.qualname} in {s.path} line {s.line}: {s.signature}" for s in symbols[:10]]
            pack.add("repo map, functions and classes with this name", "\n".join(lines))
        for symbol in symbols[:2]:
            for hit in index.symbol_code(ctx.index_path, symbol.path, symbol.qualname, limit=1):
                add(hit)
        for hit in index.search(ctx.index_path, query, limit=max(1, top)):
            add(hit)
        info = index.read_info(ctx.index_path)
    except index.CodeIndexError as err:
        raise AskError(str(err)) from None
    notes: list[str] = []
    if info is not None:
        notes.append(
            f"The code index is for commit {run.commit_sha[:10]}: {info.files} files, "
            f"{info.symbols} functions and classes."
        )
    return _answer("code", f'Where is "{one_line(query, 100)}" in the code?', pack, notes)
