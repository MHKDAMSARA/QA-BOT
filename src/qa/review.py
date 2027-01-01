from __future__ import annotations

from pydantic import BaseModel, Field

from qa.models import (
    PROOF_RANK,
    SEVERITY_RANK,
    FindingKind,
    ProofLevel,
    ReviewChoice,
    ReviewDecision,
    RunInfo,
    Severity,
    StoredFinding,
)
from qa.report import PROOF_WORDS, evidence_line, item_name
from qa.safe_text import one_line
from qa.store import Store

DEFAULT_LIMIT = 10
MIN_ID_LENGTH = 8
ACTOR = 'user'

REJECT_REASONS: dict[str, str] = {
    'false-positive': 'The tool is wrong. This is not a problem.',
    'intended': 'The behaviour is intended.',
    'duplicate': 'The same problem is already in the list.',
    'wont-fix': 'It is real, but it will not be fixed.',
    'test-is-wrong': 'The test is wrong, not the code.',
    'other': 'Another reason.',
}

_CLOSING = (ReviewChoice.ACCEPT, ReviewChoice.REJECT)
_HEX = frozenset('0123456789abcdef')


class ReviewError(Exception):
    pass


class ReviewItem(BaseModel):
    item_id: str
    finding: StoredFinding
    decision: ReviewDecision | None = None

    @property
    def is_open(self) -> bool:
        return self.decision is None or self.decision.decision not in _CLOSING


class ReviewList(BaseModel):
    project: str
    run: RunInfo
    items: list[ReviewItem] = Field(default_factory=list)
    open_total: int = 0
    waiting: int = 0
    decided: int = 0


def order_key(
    finding: StoredFinding, decision: ReviewDecision | None
) -> tuple[bool, int, int, int, str, int, str]:
    said_later = decision is not None and decision.decision is ReviewChoice.LATER
    return (
        said_later,
        -PROOF_RANK[finding.proof_level],
        -SEVERITY_RANK[finding.severity],
        -finding.first_run_id,
        finding.path,
        0 if finding.line is None else finding.line,
        finding.fingerprint,
    )


def _order(item: ReviewItem) -> tuple[bool, int, int, int, str, int, str]:
    return order_key(item.finding, item.decision)


def _item_ids(fingerprints: list[str]) -> dict[str, str]:
    ids: dict[str, str] = {}
    for fingerprint in fingerprints:
        length = MIN_ID_LENGTH
        while length < len(fingerprint) and sum(f.startswith(fingerprint[:length]) for f in fingerprints) > 1:
            length += 1
        ids[fingerprint] = fingerprint[:length]
    return ids


def load_items(store: Store, project: str) -> tuple[RunInfo, list[ReviewItem]]:
    run = store.last_run(project)
    if run is None:
        raise ReviewError('There is no finished run of this project yet. Use "qa run" first.')
    findings = store.findings_for_run(run.id)
    decisions = store.review_decisions(project)
    ids = _item_ids([finding.fingerprint for finding in findings])
    items = [
        ReviewItem(item_id=ids[f.fingerprint], finding=f, decision=decisions.get(f.fingerprint))
        for f in findings
    ]
    return run, sorted(items, key=_order)


def build_list(store: Store, project: str, limit: int = DEFAULT_LIMIT) -> ReviewList:
    run, items = load_items(store, project)
    open_items = [item for item in items if item.is_open]
    shown = open_items[: max(0, limit)]
    return ReviewList(
        project=project,
        run=run,
        items=shown,
        open_total=len(open_items),
        waiting=len(open_items) - len(shown),
        decided=len(items) - len(open_items),
    )


def find_item(store: Store, project: str, item_id: str) -> ReviewItem:
    wanted = item_id.strip().lower()
    if len(wanted) < MIN_ID_LENGTH or not _HEX.issuperset(wanted):
        raise ReviewError(
            f'An item ID has {MIN_ID_LENGTH} or more characters from 0-9 and a-f. Copy it from "qa review list".'
        )
    _run, items = load_items(store, project)
    matches = [item for item in items if item.finding.fingerprint.startswith(wanted)]
    if not matches:
        raise ReviewError(f'No finding of the last run has an ID that starts with {wanted}.')
    if len(matches) > 1:
        raise ReviewError(
            f'{len(matches)} findings have an ID that starts with {wanted}. Type more characters.'
        )
    return matches[0]


def decide(store: Store, project: str, item_id: str, choice: ReviewChoice, reason: str = '') -> ReviewItem:
    choice = ReviewChoice(choice)
    if choice is ReviewChoice.REJECT:
        if reason not in REJECT_REASONS:
            raise ReviewError('To reject, give one of these reasons: ' + ', '.join(REJECT_REASONS) + '.')
    else:
        reason = ''
    fingerprint = find_item(store, project, item_id).finding.fingerprint
    store.add_review_decision(project, fingerprint, choice, reason)
    if choice is ReviewChoice.ACCEPT:
        store.set_proof_level(project, fingerprint, ProofLevel.CONFIRMED)
    detail = {'project': project, 'finding': fingerprint, 'decision': choice.value, 'reason': reason}
    store.audit(ACTOR, 'review.decision', detail)
    return find_item(store, project, fingerprint)


def describe(finding: StoredFinding) -> list[str]:
    name = item_name(finding)
    head = f'{name[0].upper()}{name[1:]} ({PROOF_WORDS[finding.proof_level]})'
    if finding.severity is not Severity.UNKNOWN:
        head += f', severity {finding.severity.value}'
    where = one_line(finding.rule_id, 200)
    if finding.path:
        where += f' in {one_line(finding.path, 200)}'
        if finding.line is not None:
            where += f' line {finding.line}'
    where += f', tool {one_line(finding.tool, 60)}'
    lines = [head, where]
    if finding.kind is not FindingKind.SECRET and finding.message:
        lines.append(one_line(finding.message, 300))
    if finding.kind in (FindingKind.API, FindingKind.WEB) and finding.snippet:
        lines.append('Evidence: ' + one_line(evidence_line(finding.snippet), 500))
    if finding.kind is FindingKind.MUTANT and finding.snippet:
        lines.append('Code: ' + one_line(evidence_line(finding.snippet), 300))
    return lines


def decision_words(decision: ReviewDecision | None) -> str:
    if decision is None:
        return 'No decision yet.'
    reason = f' ({decision.reason})' if decision.reason else ''
    return f'Your decision: {decision.decision.value}{reason}, at {one_line(decision.decided_at, 30)}.'


def render_item(item: ReviewItem) -> str:
    finding = item.finding
    text = describe(finding)
    indent = ' ' * (len(item.item_id) + 2)
    lines = [f'{item.item_id}  {text[0]}', *(indent + line for line in text[1:])]
    lines.append(f'{indent}First seen in run {finding.first_run_id}. Last seen in run {finding.last_run_id}.')
    lines.append(indent + decision_words(item.decision))
    return '\n'.join(lines) + '\n'


def render_list(review: ReviewList) -> str:
    run = review.run
    lines = [f'Review list of {one_line(review.project, 80)}: run {run.id}, commit {run.commit_sha[:10]}.']
    if review.open_total == 0:
        lines.append('Nothing waits for your decision.')
    else:
        lines.append(f'{review.open_total} item(s) wait for your decision. Showing {len(review.items)}.')
    for item in review.items:
        text = describe(item.finding)
        mark = '  [you said: later]' if item.decision is not None else ''
        indent = ' ' * (len(item.item_id) + 2)
        lines += ['', f'{item.item_id}  {text[0]}{mark}', *(indent + line for line in text[1:])]
    lines.append('')
    if review.waiting:
        lines.append(f'{review.waiting} more item(s) are waiting. Use --limit to see more.')
    if review.decided:
        lines.append(f'{review.decided} item(s) of this run already have your decision.')
    if review.items:
        lines += [
            'Decide with:',
            '  qa review accept ID',
            f'  qa review reject ID --reason REASON   (reasons: {", ".join(REJECT_REASONS)})',
            '  qa review later ID',
        ]
    return '\n'.join(lines).rstrip('\n') + '\n'
