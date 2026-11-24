"""The pipeline: a fixed list of stages in normal code.

Rule (PLAN.md, section 4, rule 1): code controls the steps. The stages
and their order are fixed here:

 1. load qa.toml, open the store, make the runner
 2. clean copy of the commit (tracked files only)
 3. sandbox self-checks
 4. start the run in the store
 5. scanners (secret scanners first), then update the code index
 6. tests
 7. run every failed test again alone
 7b. API tests against the test copy of the app, if qa.toml turns them on
 7c. the mutation step (small changes that the tests must notice), if qa.toml turns it on
 8. mask secrets in every text
 9. store results, coverage, findings and "not tested" entries
10. finish the run and write the reports

The code index (stage 5) is an extra. If it cannot be made, the run goes
on and the report says so under "not tested".

Every stage writes one or more lines to the audit log. The audit log gets
no command output: only the program name, exit code, duration and
"timed out".
"""

from __future__ import annotations

import os
import secrets
import shutil
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from qa import __version__
from qa.adapters import get_adapter
from qa.adapters.base import LanguageAdapter, TestRunOutput
from qa.adapters.python_pytest import COVERAGE_XML_FILE
from qa.apistage import AREA as API_AREA
from qa.apistage import ApiStage, run_api_stage
from qa.checkout import CheckoutError, clean_checkout
from qa.config import ConfigError, load_config
from qa.fingerprint import flaky_test_fingerprint, test_failure_fingerprint
from qa.index import index_file, update_index
from qa.mutation import MutationStage, run_mutation_stage
from qa.models import (
    Finding,
    FindingKind,
    NotTested,
    ProofLevel,
    QaConfig,
    RunCounts,
    RunStatus,
    SandboxConfig,
    SandboxLevel,
    ScannersConfig,
    TestOutcome,
    TestResult,
)
from qa.paths import QaPaths
from qa.redact import MASK_TEXT, MIN_SECRET_LENGTH, SecretMask
from qa.report import render_text_summary, write_reports
from qa.runner import CommandResult, CommandRunner, RunnerError
from qa.sandbox import make_runner
from qa.scanners import ScanOutput, collect_secret_strings, run_all
from qa.scope import scope_file
from qa.selfcheck import SelfCheckResult, run_self_checks
from qa.webcheck import WebStage, run_web_stage
from qa.codecheck import TOOL as CODE_TOOL
from qa.codecheck import audit
from qa.store import Store, StoreError

ACTOR = "qa"
TRIGGERS = ("manual", "push", "nightly")

EXIT_OK = 0  # the run finished and found nothing new
EXIT_NEW_FINDINGS = 1  # the run finished and there are new findings
EXIT_FAILED = 2  # the pipeline itself failed

MAX_ERROR_TEXT = 200
SELF_CHECK_AREA = "sandbox self-checks"
SELF_CHECK_SKIPPED = (
    'The sandbox backend is "none". Commands run on this machine, so the sandbox could not be checked.'
)
RERUN_AREA = "rerun"
INDEX_AREA = "code index"

# A tool can cut a long text: "abcdef...uvwxyz", or it stops in the middle.
# Then only a part of a secret is left, and the normal mask does not see it.
CUT_MARKS = ("...", "\u2026")
MIN_CUT_PART = 4  # shorter parts are left alone: they would hide normal words

_FAILED_OUTCOMES = (TestOutcome.FAILED, TestOutcome.ERROR)
_TEST_KINDS = (FindingKind.TEST_FAILURE, FindingKind.FLAKY_TEST)


@dataclass(frozen=True)
class Parts:
    """The pieces the pipeline calls. Tests can replace single pieces."""

    make_runner: Callable[[SandboxConfig], CommandRunner] = make_runner
    get_adapter: Callable[[str], LanguageAdapter] = get_adapter
    run_scanners: Callable[[Sequence[str], ScannersConfig, Path, CommandRunner, Path], list[ScanOutput]] = run_all
    self_checks: Callable[[CommandRunner, Path], list[SelfCheckResult]] = run_self_checks


@dataclass(frozen=True)
class PipelineResult:
    status: RunStatus
    exit_code: int
    run_id: int | None = None  # None: the pipeline stopped before the run was started
    counts: RunCounts | None = None
    markdown_path: Path | None = None
    html_path: Path | None = None
    summary: str = ""  # a few lines for the terminal
    message: str = ""  # one simple sentence when the pipeline failed


class _Stop(Exception):
    """The pipeline must stop before the run starts. ``reason`` is safe to show."""

    def __init__(self, stage: str, reason: str) -> None:
        super().__init__(reason)
        self.stage = stage
        self.reason = reason


class _Verdict(StrEnum):
    REPRODUCED = "reproduced"  # failed in the same way in every rerun
    FLAKY = "flaky"  # passed in at least one rerun
    REPORTED = "reported"  # not proven


@dataclass(frozen=True)
class _Context:
    store: Store
    parts: Parts
    config: QaConfig
    runner: CommandRunner
    adapter: LanguageAdapter
    work_dir: Path
    out_dir: Path
    run_id: int
    index_path: Path | None = None  # None: this run keeps no code index
    scope_path: Path | None = None  # your scope file for the API tests. None: no API tests
    trigger: str = "manual"  # what started the run


@dataclass
class _Secrets:
    """The mask of the run. None until the secret scanners are done."""

    mask: RunMask | None = None


@dataclass(frozen=True)
class _TestPart:
    results: list[TestResult]  # masked, with the final outcome
    findings: list[Finding]
    unrun_reasons: list[str]  # one entry per failed test whose rerun could not run


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def _failed(message: str, run_id: int | None = None) -> PipelineResult:
    return PipelineResult(status=RunStatus.FAILED, exit_code=EXIT_FAILED, run_id=run_id, message=message)


def _new_run_name() -> str:
    """Folder name of one run. Each run gets its own work and out folder."""
    return f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}"


def _command_detail(command: CommandResult | None) -> dict[str, Any]:
    """What the audit log may know about a command. Never its output."""
    if command is None:
        return {"program": "", "exit_code": None, "duration_s": 0.0, "timed_out": False}
    return {
        "program": Path(command.argv[0]).name if command.argv else "",
        "exit_code": command.exit_code,
        "duration_s": round(command.duration_s, 3),
        "timed_out": command.timed_out,
    }


def _error_text(exc: BaseException, mask: RunMask | None) -> str:
    """A short masked error text. Empty while the secrets of the run are not known."""
    if mask is None:
        return ""
    # Mask first, then cut: a cut must not leave half a secret.
    return mask.mask(" ".join(str(exc).split()))[:MAX_ERROR_TEXT]


def _test_path(test_id: str) -> str:
    return test_id.split("::", 1)[0]


# --------------------------------------------------------------------------
# The mask of one run
# --------------------------------------------------------------------------


def _start_before(text: str, end: int, secret: str) -> int:
    """Length of the longest start of ``secret`` that stands right before ``end``."""
    for size in range(min(len(secret) - 1, end), MIN_CUT_PART - 1, -1):
        if text.startswith(secret[:size], end - size):
            return size
    return 0


def _end_after(text: str, start: int, secret: str) -> int:
    """Length of the longest end of ``secret`` that stands right after ``start``."""
    for size in range(min(len(secret) - 1, len(text) - start), MIN_CUT_PART - 1, -1):
        if text.startswith(secret[-size:], start):
            return size
    return 0


def _cut_places(text: str) -> tuple[list[int], list[int]]:
    """Where a cut text can end (before a cut mark, or the end of the text)
    and where it can go on (after a cut mark, or the start of the text)."""
    ends, starts = [len(text)], [0]
    for mark in CUT_MARKS:
        index = text.find(mark)
        while index != -1:
            ends.append(index)
            starts.append(index + len(mark))
            index = text.find(mark, index + 1)
    return ends, starts


def _mask_cut_ends(text: str, secrets: Sequence[str]) -> str:
    """Mask the start or the end of a secret that stands next to a cut."""
    ends, starts = _cut_places(text)
    spans: list[tuple[int, int]] = []
    for secret in secrets:
        spans += [(end - size, end) for end in ends if (size := _start_before(text, end, secret))]
        spans += [(start, start + size) for start in starts if (size := _end_after(text, start, secret))]
    parts: list[str] = []
    position = 0
    for begin, stop in sorted(spans):
        if begin >= position:  # a span inside an earlier span is already masked
            parts += [text[position:begin], MASK_TEXT]
            position = stop
    return "".join(parts) + text[position:]


class RunMask:
    """Masks the secrets of one run: whole secrets, and cut-off parts of them.

    The secret strings stay in memory only. ``repr`` does not show them.
    """

    __slots__ = ("_secrets", "_whole")

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self._secrets = tuple(s for s in dict.fromkeys(secrets) if len(s) >= MIN_SECRET_LENGTH)
        self._whole = SecretMask(self._secrets)

    def mask(self, text: str) -> str:
        """For free text (messages, snippets, reasons)."""
        return _mask_cut_ends(self._whole.mask(text), self._secrets)

    def mask_name(self, text: str) -> str:
        """For IDs and paths: whole secrets only. A cut is not expected
        there, and the cut rule could hide the start of a normal name."""
        return self._whole.mask(text)

    def __len__(self) -> int:
        return len(self._whole)

    def __repr__(self) -> str:
        return f"RunMask({len(self)} strings)"


# --------------------------------------------------------------------------
# Stages 1 to 3: before the run starts
# --------------------------------------------------------------------------


def _prepare(store: Store, parts: Parts, project_dir: Path) -> tuple[QaConfig, CommandRunner, LanguageAdapter]:
    try:
        config = load_config(project_dir)
    except ConfigError as err:
        raise _Stop("config", str(err)) from None
    try:
        adapter = parts.get_adapter(config.project.language)
    except KeyError as err:
        raise _Stop("config", str(err.args[0])) from None
    try:
        # No fallback: if the sandbox from qa.toml is not there, the run stops.
        runner = parts.make_runner(config.sandbox)
    except RunnerError as err:
        raise _Stop("sandbox", str(err)) from None
    detail = {"project": config.project.name, "language": config.project.language, "sandbox": runner.level.value}
    store.audit(ACTOR, "run.config", detail)
    return config, runner, adapter


def _checkout(store: Store, project_dir: Path, commit: str, work_dir: Path, out_dir: Path) -> str:
    try:
        sha = clean_checkout(project_dir, commit, work_dir)
        out_dir.mkdir(parents=True, mode=0o700)
    except CheckoutError as err:
        raise _Stop("checkout", str(err)) from None
    except OSError:
        raise _Stop("checkout", f"The output folder cannot be made: {out_dir}") from None
    store.audit(ACTOR, "run.checkout", {"commit": sha, "folder": work_dir.name})
    return sha


def _self_checks(store: Store, parts: Parts, runner: CommandRunner, work_dir: Path) -> list[NotTested]:
    """Stop the run if a check fails on a real sandbox."""
    try:
        results = parts.self_checks(runner, work_dir)
    except RunnerError as err:
        raise _Stop("self-check", f"The sandbox does not work. {err}") from None
    for check in results:
        detail = {"check": check.name, "passed": check.passed, "applicable": check.applicable, "detail": check.detail}
        store.audit(ACTOR, "run.selfcheck", detail)
    for check in results:
        if check.applicable and not check.passed:
            raise _Stop("self-check", f'The sandbox self-check "{check.name}" failed: {check.detail}. The run was stopped.')
    if runner.level == SandboxLevel.NONE or any(not check.applicable for check in results):
        return [NotTested(area=SELF_CHECK_AREA, reason=SELF_CHECK_SKIPPED)]
    return []


# --------------------------------------------------------------------------
# Stages 5 to 7: collect
# --------------------------------------------------------------------------


def _scan(ctx: _Context) -> list[ScanOutput]:
    scanners = ctx.config.scanners
    outputs = ctx.parts.run_scanners(scanners.enabled, scanners, ctx.work_dir, ctx.runner, ctx.out_dir)
    for output in outputs:
        detail = {
            "run_id": ctx.run_id,
            "scanner": output.scanner,
            "findings": len(output.findings),
            "not_tested": len(output.not_tested),
            **_command_detail(output.command),
        }
        ctx.store.audit(ACTOR, "run.scanner", detail)
    return outputs


def _update_code_index(ctx: _Context, mask: RunMask) -> list[NotTested]:
    """Bring the code index to the commit of this run.

    This runs before the tests, so a file that a test writes into the
    clean copy is never indexed. Every text is masked before it is stored.
    The index is an extra: an error here does not end the run.
    """
    if ctx.index_path is None:
        return []
    project = ctx.config.project.name
    sha = ctx.store.get_run(ctx.run_id).commit_sha
    try:
        stats = update_index(ctx.index_path, project, sha, ctx.work_dir, mask.mask if len(mask) else None)
    except Exception as exc:  # noqa: BLE001 - the test results matter more than the index
        name = type(exc).__name__
        ctx.store.audit(ACTOR, "run.index", {"run_id": ctx.run_id, "updated": False, "error": name})
        reason = f'The code index could not be updated ({name}). "qa ask code" does not work for this run.'
        return [NotTested(area=INDEX_AREA, reason=reason)]
    ctx.store.audit(ACTOR, "run.index", {"run_id": ctx.run_id, "updated": True, **stats.model_dump()})
    return []


def _run_tests(ctx: _Context) -> TestRunOutput:
    output = ctx.adapter.run_tests(ctx.work_dir, ctx.runner, ctx.out_dir, ctx.config.tests)
    detail = {"run_id": ctx.run_id, "results": len(output.results), **_command_detail(output.command)}
    ctx.store.audit(ACTOR, "run.tests", detail)
    return output


def _rerun(ctx: _Context, results: Sequence[TestResult], times: int) -> dict[str, list[TestResult]]:
    """Run every failed test again alone, ``times`` times. Test ID -> its rerun results."""
    ids = [result.test_id for result in results if result.outcome in _FAILED_OUTCOMES]
    again: dict[str, list[TestResult]] = {test_id: [] for test_id in ids}
    if not ids:
        return again
    for _ in range(times):
        for result in ctx.adapter.rerun(ctx.work_dir, ctx.runner, ctx.out_dir, ids, ctx.config.tests):
            if result.test_id in again:
                again[result.test_id].append(result)
    return again


def _could_not_run(result: TestResult) -> bool:
    """An error with no exception type: the rerun itself did not work
    (program missing, timeout). It proves nothing about the test."""
    return result.outcome is TestOutcome.ERROR and not result.exception_type


def _judge(first: TestResult, again: Sequence[TestResult], times: int) -> _Verdict:
    """Rule (PLAN.md, section 4, rule 4): "reproduced" only if EVERY rerun
    failed with the same outcome and the same known exception type."""
    if any(result.outcome is TestOutcome.PASSED for result in again):
        return _Verdict.FLAKY
    if times <= 0 or len(again) != times or not first.exception_type:
        return _Verdict.REPORTED
    same = all(r.outcome is first.outcome and r.exception_type == first.exception_type for r in again)
    return _Verdict.REPRODUCED if same else _Verdict.REPORTED


def _unrun_reason(again: Sequence[TestResult], times: int) -> str:
    """Why a rerun gave no proof, or "" when every rerun really ran."""
    for result in again:
        if _could_not_run(result):
            return result.message or "The rerun gave no result."
    return "The rerun gave no result." if len(again) < times else ""


def _mask_result(mask: RunMask, result: TestResult) -> TestResult:
    # The test ID is masked too: a parametrized test can have a secret in its ID.
    update = {name: mask.mask_name(getattr(result, name)) for name in ("test_id", "exception_type", "top_frame")}
    update["message"] = mask.mask(result.message)
    return result.model_copy(update=update)


def _test_finding(result: TestResult, verdict: _Verdict, tool: str) -> Finding:
    """The finding for one failed test. ``result`` is already masked, so
    no secret goes into the fingerprint."""
    if verdict is _Verdict.FLAKY:
        fingerprint = flaky_test_fingerprint(result.test_id)
        kind = FindingKind.FLAKY_TEST
    else:
        fingerprint = test_failure_fingerprint(result.test_id, result.exception_type, result.top_frame)
        kind = FindingKind.TEST_FAILURE
    proven = verdict is _Verdict.REPRODUCED
    return Finding(
        fingerprint=fingerprint,
        kind=kind,
        tool=tool,
        rule_id=result.test_id,
        path=_test_path(result.test_id),
        message=result.message,
        proof_level=ProofLevel.REPRODUCED if proven else ProofLevel.TOOL_REPORTED,
    )


def _judge_tests(
    results: Sequence[TestResult], reruns: dict[str, list[TestResult]], times: int, mask: RunMask, tool: str
) -> _TestPart:
    stored: list[TestResult] = []
    findings: list[Finding] = []
    unrun: list[str] = []
    for first in results:
        masked = _mask_result(mask, first)
        if first.outcome not in _FAILED_OUTCOMES:
            stored.append(masked)
            continue
        again = reruns.get(first.test_id, [])
        verdict = _judge(first, again, times)
        if verdict is _Verdict.FLAKY:
            masked = masked.model_copy(update={"outcome": TestOutcome.FLAKY})
        elif times > 0 and _unrun_reason(again, times):
            unrun.append(_unrun_reason(again, times))
        stored.append(masked)
        findings.append(_test_finding(masked, verdict, tool))
    return _TestPart(results=stored, findings=findings, unrun_reasons=unrun)


def _rerun_note(unrun_reasons: Sequence[str]) -> list[NotTested]:
    if not unrun_reasons:
        return []
    reason = (
        f"Failed tests that could not be run again alone: {len(unrun_reasons)}. "
        f"They are not proven. First reason: {unrun_reasons[0]}"
    )
    return [NotTested(area=RERUN_AREA, reason=reason)]


# --------------------------------------------------------------------------
# Stages 8 and 9: mask and store
# --------------------------------------------------------------------------


def _mask_finding(mask: RunMask, finding: Finding) -> Finding:
    update: dict[str, Any] = {name: mask.mask_name(getattr(finding, name)) for name in ("rule_id", "path")}
    update["message"] = mask.mask(finding.message)
    if finding.kind is FindingKind.SECRET:
        update["snippet"] = None  # rule: a secret is never stored
    elif finding.snippet is not None:
        update["snippet"] = mask.mask(finding.snippet)
    return finding.model_copy(update=update)


def _mask_not_tested(mask: RunMask, item: NotTested) -> NotTested:
    return NotTested(area=mask.mask_name(item.area), reason=mask.mask(item.reason))


def _api_tests(ctx: _Context) -> ApiStage:
    """Stage 7b: API tests against the test copy of the app, if qa.toml turns them on."""
    config = ctx.config.api
    if not config.enabled or ctx.scope_path is None:
        stage = ApiStage()
        previous = ctx.store.previous_run(ctx.run_id)
        if previous is not None and any(f.kind is FindingKind.API for f in ctx.store.findings_for_run(previous.id)):
            # "Off" must not make the older API findings look fixed.
            stage.incomplete = True
            reason = "The API tests are off in qa.toml. Their older findings are kept as known."
            stage.not_tested.append(NotTested(area=API_AREA, reason=reason))
        return stage
    stage = run_api_stage(config, ctx.scope_path, ctx.work_dir, ctx.out_dir, ctx.runner.level, os.environ)
    ctx.store.audit(ACTOR, "run.api", {"run_id": ctx.run_id, **stage.detail, "incomplete": stage.incomplete})
    return stage


def _code_audit(ctx: _Context) -> list[ScanOutput]:
    """The built-in code audit, if qa.toml turns it on. Its findings go with the scanners."""
    if not ctx.config.code.enabled:
        return []
    findings, notes, secrets = audit(ctx.work_dir)
    ctx.store.audit(ACTOR, "run.code", {"run_id": ctx.run_id, "findings": len(findings)})
    return [ScanOutput(scanner=CODE_TOOL, findings=findings, not_tested=notes, secret_strings=secrets)]


def _web_check(ctx: _Context) -> WebStage:
    """The website check, if qa.toml turns it on. When it is off, older website findings stay known."""
    config = ctx.config.web
    if not config.enabled or ctx.scope_path is None:
        return WebStage(incomplete=True)
    stage = run_web_stage(config, ctx.scope_path, ctx.work_dir, ctx.out_dir, ctx.runner.level, os.environ)
    ctx.store.audit(ACTOR, "run.web", {"run_id": ctx.run_id, **stage.detail, "incomplete": stage.incomplete})
    return stage


def _mutation(ctx: _Context, tests: _TestPart, tests_incomplete: bool) -> MutationStage:
    """Stage 7c: the mutation step, if qa.toml turns it on (by default only in a nightly run)."""
    config = ctx.config.mutation
    if not config.enabled or (config.nightly_only and ctx.trigger != "nightly"):
        return MutationStage()  # nothing was tried: the gaps of the run before stay known
    green = (
        not tests_incomplete
        and bool(tests.results)
        and all(result.outcome in (TestOutcome.PASSED, TestOutcome.SKIPPED) for result in tests.results)
    )
    previous = ctx.store.previous_run(ctx.run_id)
    known = (
        [f.fingerprint for f in ctx.store.findings_for_run(previous.id) if f.kind is FindingKind.MUTANT]
        if previous is not None
        else []
    )
    stage = run_mutation_stage(
        config,
        ctx.config.tests,
        ctx.config.project.language,
        ctx.runner,
        ctx.work_dir,
        ctx.out_dir,
        ctx.out_dir / COVERAGE_XML_FILE,
        green,
        seed=str(ctx.run_id),
        known=known,
    )
    ctx.store.audit(ACTOR, "run.mutation", {"run_id": ctx.run_id, **stage.detail})
    return stage


def _carried(
    ctx: _Context,
    findings: Sequence[Finding],
    outputs: Sequence[ScanOutput],
    tests_incomplete: bool,
    api_incomplete: bool = False,
    mutation: MutationStage | None = None,
    web_incomplete: bool = False,
) -> list[Finding]:
    """Older findings that must stay known in this run.

    If the tests, the API tests or a scanner did not run fully, "not seen
    in this run" does not mean "fixed". So the findings of the previous
    finished run are passed on unchanged: test findings when the test
    results are incomplete, API findings when the API tests are
    incomplete, and the findings of every scanner that has a "not tested"
    entry in this run.
    """
    previous = ctx.store.previous_run(ctx.run_id)
    if previous is None:
        return []
    failed_scanners = {output.scanner for output in outputs if output.not_tested}
    seen = {finding.fingerprint for finding in findings}
    carried: list[Finding] = []
    for old in ctx.store.findings_for_run(previous.id):
        if old.kind in _TEST_KINDS:
            keep = tests_incomplete
        elif old.kind is FindingKind.API:
            keep = api_incomplete
        elif old.kind is FindingKind.WEB:
            keep = web_incomplete
        elif old.kind is FindingKind.MUTANT:
            # A gap stays known until its change was tried again. It is gone
            # when the step listed the changes and this one is not possible
            # any more (the code changed).
            tried = mutation.tried if mutation is not None else set()
            possible = mutation.possible if mutation is not None else None
            keep = old.fingerprint not in tried and (possible is None or old.fingerprint in possible)
        else:
            keep = old.tool in failed_scanners
        if keep and old.fingerprint not in seen:
            carried.append(Finding.model_validate(old.model_dump(include=set(Finding.model_fields))))
    return carried


def _store_all(
    ctx: _Context,
    tests: _TestPart,
    test_out: TestRunOutput,
    findings: Sequence[Finding],
    carried: Sequence[Finding],
    not_tested: Sequence[NotTested],
) -> None:
    ctx.store.add_test_results(ctx.run_id, tests.results)
    ctx.store.add_coverage(ctx.run_id, test_out.coverage)
    stored = ctx.store.record_findings(ctx.run_id, [*findings, *carried])
    ctx.store.add_not_tested(ctx.run_id, not_tested)
    detail = {
        "run_id": ctx.run_id,
        "tests": len(tests.results),
        "findings": len(stored),
        "new": sum(1 for finding in stored if finding.is_new),
        "carried": len(carried),
        "not_tested": len(not_tested),
    }
    ctx.store.audit(ACTOR, "run.store", detail)


# --------------------------------------------------------------------------
# Stages 5 to 10 together
# --------------------------------------------------------------------------


def _collect_and_report(
    ctx: _Context, run_secrets: _Secrets, not_tested: list[NotTested], reports_dir: Path
) -> PipelineResult:
    outputs = _scan(ctx)  # stage 5
    outputs.extend(_code_audit(ctx))
    mask = RunMask(collect_secret_strings(outputs))  # kept in memory only
    run_secrets.mask = mask
    index_notes = _update_code_index(ctx, mask)

    test_out = _run_tests(ctx)  # stage 6
    times = max(0, ctx.config.tests.rerun_failed)
    reruns = _rerun(ctx, test_out.results, times)  # stage 7
    tests = _judge_tests(test_out.results, reruns, times, mask, ctx.adapter.name)
    by_verdict = {level.value: 0 for level in (ProofLevel.REPRODUCED, ProofLevel.TOOL_REPORTED)}
    for finding in tests.findings:
        by_verdict[finding.proof_level.value] += 1
    ctx.store.audit(ACTOR, "run.rerun", {"run_id": ctx.run_id, "tests": len(reruns), "times": times, **by_verdict})

    api = _api_tests(ctx)  # stage 7b
    web = _web_check(ctx)  # the website check, if qa.toml turns it on
    tests_incomplete = any(item.area == "tests" for item in test_out.not_tested)
    mutation = _mutation(ctx, tests, tests_incomplete)  # stage 7c

    # Stage 8: nothing below this line holds an unmasked text.
    findings = (
        [_mask_finding(mask, f) for output in outputs for f in output.findings]
        + tests.findings
        + [_mask_finding(mask, f) for f in [*api.findings, *web.findings, *mutation.findings]]
    )
    not_tested = [
        *not_tested,
        *(item for output in outputs for item in output.not_tested),
        *index_notes,
        *test_out.not_tested,
        *_rerun_note(tests.unrun_reasons),
        *api.not_tested,
        *web.not_tested,
        *mutation.not_tested,
    ]
    not_tested = [_mask_not_tested(mask, item) for item in not_tested]
    ctx.store.audit(ACTOR, "run.mask", {"run_id": ctx.run_id, "secret_strings": len(mask)})

    carried = _carried(ctx, findings, outputs, tests_incomplete, api.incomplete, mutation, web.incomplete)
    _store_all(ctx, tests, test_out, findings, carried, not_tested)  # stage 9

    ctx.store.finish_run(ctx.run_id, RunStatus.FINISHED)  # stage 10
    report = ctx.store.build_report(ctx.run_id)
    markdown_path, html_path = write_reports(report, reports_dir)
    exit_code = EXIT_NEW_FINDINGS if report.counts.findings_new > 0 else EXIT_OK
    detail = {"run_id": ctx.run_id, "status": RunStatus.FINISHED.value, "exit_code": exit_code}
    ctx.store.audit(ACTOR, "run.finish", detail)
    return PipelineResult(
        status=RunStatus.FINISHED,
        exit_code=exit_code,
        run_id=ctx.run_id,
        counts=report.counts,
        markdown_path=markdown_path,
        html_path=html_path,
        summary=render_text_summary(report),
    )


def _fail_run(store: Store, run_id: int, exc: Exception, mask: RunMask | None) -> PipelineResult:
    """The pipeline broke after the run was started. No traceback for the user."""
    name = type(exc).__name__
    text = _error_text(exc, mask)
    store.finish_run(run_id, RunStatus.FAILED)
    store.audit(ACTOR, "run.error", {"run_id": run_id, "error": name, "message": text})
    return _failed(f"Run {run_id} failed in the pipeline ({name}). {text}".strip(), run_id)


def _run(
    store: Store, parts: Parts, project_dir: Path, paths: QaPaths, name: str, commit: str, trigger: str
) -> PipelineResult:
    work_dir = paths.work.resolve() / name
    out_dir = paths.out.resolve() / name
    config, runner, adapter = _prepare(store, parts, project_dir)  # stage 1
    sha = _checkout(store, project_dir, commit, work_dir, out_dir)  # stage 2
    not_tested = _self_checks(store, parts, runner, work_dir)  # stage 3

    run_id = store.start_run(config.project.name, sha, runner.level, runner.describe(), trigger, __version__)  # stage 4
    detail = {"run_id": run_id, "commit": sha, "trigger": trigger, "sandbox": runner.level.value}
    store.audit(ACTOR, "run.start", detail)

    index_path = index_file(paths.index.resolve(), config.project.name)
    scope_path = scope_file(paths.scopes.resolve(), config.project.name)
    ctx = _Context(store, parts, config, runner, adapter, work_dir, out_dir, run_id, index_path, scope_path, trigger)
    run_secrets = _Secrets()
    try:
        return _collect_and_report(ctx, run_secrets, not_tested, paths.reports)
    except Exception as exc:  # noqa: BLE001 - every error must end the run as FAILED
        return _fail_run(store, run_id, exc, run_secrets.mask)
    except BaseException:
        # For example Ctrl+C. The run must not stay "running" for ever.
        store.finish_run(run_id, RunStatus.FAILED)
        store.audit(ACTOR, "run.error", {"run_id": run_id, "error": "stopped", "message": ""})
        raise


def run_pipeline(
    project_dir: Path,
    paths: QaPaths,
    *,
    commit: str = "HEAD",
    trigger: str = "manual",
    parts: Parts | None = None,
) -> PipelineResult:
    """Run all stages for one commit of the project in ``project_dir``.

    Exit code in the result: 0 = finished, nothing new. 1 = finished, new
    findings. 2 = the pipeline failed (``message`` says why).
    """
    if trigger not in TRIGGERS:
        return _failed(f"The trigger must be one of: {', '.join(TRIGGERS)}.")
    try:
        paths.ensure()
        store = Store.open(paths.store)
    except StoreError as err:
        return _failed(f"The store cannot be opened. {err}")
    except OSError:
        return _failed(f"The tool folder cannot be used: {paths.home}")
    name = _new_run_name()
    with store:
        try:
            return _run(store, parts or Parts(), project_dir.resolve(), paths, name, commit, trigger)
        except _Stop as stop:
            store.audit(ACTOR, "run.stop", {"stage": stop.stage, "reason": stop.reason})
            return _failed(stop.reason)
        finally:
            # The clean copy is removed. The raw tool output in out/ is kept.
            shutil.rmtree(paths.work.resolve() / name, ignore_errors=True)
