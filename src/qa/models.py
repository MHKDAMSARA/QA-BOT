"""Shared data models. Every module codes against these.

Rules that these models carry (see PLAN.md, section 4 and section 9):

* Every finding has a proof level. The word "bug" is only used from
  ``REPRODUCED`` upward.
* A secret is never stored. A finding of kind ``SECRET`` has ``snippet=None``.
* Every job says what it needs to run (hardware profile + capabilities).
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# --------------------------------------------------------------------------
# Enums
# --------------------------------------------------------------------------


class ProofLevel(StrEnum):
    """How strong the evidence for a finding is. Order matters (see PROOF_RANK)."""

    IDEA = "idea"  # a guess, for example from a model
    TOOL_REPORTED = "tool_reported"  # a scanner or a test run reported it once
    REPRODUCED = "reproduced"  # it happened again when replayed
    CONFIRMED = "confirmed"  # a human said: yes, this is real


PROOF_RANK: dict[ProofLevel, int] = {
    ProofLevel.IDEA: 0,
    ProofLevel.TOOL_REPORTED: 1,
    ProofLevel.REPRODUCED: 2,
    ProofLevel.CONFIRMED: 3,
}


class FindingKind(StrEnum):
    TEST_FAILURE = "test_failure"
    FLAKY_TEST = "flaky_test"
    SAST = "sast"  # static analysis of source code
    DEPENDENCY = "dependency"  # known vulnerability in a dependency
    SECRET = "secret"  # a secret (key, password) found in the code
    API = "api"  # an answer of the test system that is wrong (API tests)
    MUTANT = "mutant"  # a small change in the code that no test notices: a gap in the tests
    WEB = "web"  # a problem of a page of your website (website check)


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"
    UNKNOWN = "unknown"


SEVERITY_RANK: dict[Severity, int] = {
    Severity.CRITICAL: 5,
    Severity.HIGH: 4,
    Severity.MEDIUM: 3,
    Severity.LOW: 2,
    Severity.INFO: 1,
    Severity.UNKNOWN: 0,
}


class TestOutcome(StrEnum):
    __test__ = False  # tell pytest this is not a test class

    PASSED = "passed"
    FAILED = "failed"  # an assertion failed
    ERROR = "error"  # the test could not run (setup error, crash)
    SKIPPED = "skipped"
    FLAKY = "flaky"  # failed, then passed when run again alone


class SandboxLevel(StrEnum):
    """How strong the wall around executed code is."""

    NONE = "none"  # runs directly on the host. Not isolated.
    BASIC = "basic"  # rootless container. Shares the kernel with the host.
    GVISOR = "gvisor"  # rootless container with the gVisor runtime
    MICROVM = "microvm"  # a small virtual machine


class Profile(StrEnum):
    """Hardware level. Decides which features are ON (PLAN.md, section 5)."""

    NONE = "none"
    CPU_SMALL = "cpu-small"
    GPU_8_12 = "gpu-8-12"
    GPU_16 = "gpu-16"
    GPU_24 = "gpu-24"
    GPU_48_PLUS = "gpu-48+"


PROFILE_RANK: dict[Profile, int] = {
    Profile.NONE: 0,
    Profile.CPU_SMALL: 1,
    Profile.GPU_8_12: 2,
    Profile.GPU_16: 3,
    Profile.GPU_24: 4,
    Profile.GPU_48_PLUS: 5,
}


class RunStatus(StrEnum):
    RUNNING = "running"
    FINISHED = "finished"  # the pipeline ran to the end (tests may have failed)
    FAILED = "failed"  # the pipeline itself broke, or a self-check stopped it


class JobStatus(StrEnum):
    QUEUED = "queued"
    CLAIMED = "claimed"
    DONE = "done"
    FAILED = "failed"


# --------------------------------------------------------------------------
# Results of one run
# --------------------------------------------------------------------------


class TestResult(BaseModel):
    """One test case from one test run."""

    __test__ = False

    test_id: str  # stable ID, for example "tests/test_x.py::test_name"
    outcome: TestOutcome
    duration_s: float = 0.0
    message: str = ""  # short failure text. Must be masked before it is stored.
    exception_type: str = ""  # for example "AssertionError". Empty if unknown.
    top_frame: str = ""  # "path/to/file.py:function" of the deepest in-project frame. No line number.


class CoverageFile(BaseModel):
    path: str  # relative to the project root, forward slashes
    lines_valid: int
    lines_covered: int


class Finding(BaseModel):
    """One problem reported by a test run or a scanner."""

    fingerprint: str  # stable ID, see qa.fingerprint
    kind: FindingKind
    tool: str  # "pytest", "opengrep", "osv-scanner", ...
    rule_id: str  # scanner rule, or the test ID for test failures
    severity: Severity = Severity.UNKNOWN
    path: str = ""  # relative to the project root, forward slashes
    line: int | None = None
    message: str = ""
    snippet: str | None = None  # ALWAYS None for kind SECRET
    proof_level: ProofLevel = ProofLevel.TOOL_REPORTED
    former: str = Field(default="", exclude=True)  # the fingerprint of an older version: what is stored under it is taken over


class NotTested(BaseModel):
    """Something the run did NOT check, and why. Shown in every report."""

    area: str  # short name, for example "dependency scan"
    reason: str  # one simple sentence


# --------------------------------------------------------------------------
# Jobs
# --------------------------------------------------------------------------


class JobNeeds(BaseModel):
    """What a job needs to run. A job waits if the worker cannot give it."""

    profile: Profile = Profile.NONE
    capabilities: list[str] = Field(default_factory=list)  # for example ["kvm", "adb"]


class Job(BaseModel):
    id: int
    kind: str  # for example "run"
    payload: dict[str, Any] = Field(default_factory=dict)
    needs: JobNeeds = Field(default_factory=JobNeeds)
    status: JobStatus = JobStatus.QUEUED
    created_at: str = ""
    claimed_at: str | None = None
    claimed_by: str | None = None
    finished_at: str | None = None
    error: str | None = None


class WaitingJob(BaseModel):
    """A queued job that this worker cannot run, with the reason in simple words."""

    job: Job
    reason: str  # for example "needs profile gpu-24, this machine is none"


# --------------------------------------------------------------------------
# What the report is built from. Every number comes from SQL.
# --------------------------------------------------------------------------


class RunInfo(BaseModel):
    id: int
    project: str
    commit_sha: str
    started_at: str
    finished_at: str | None = None
    status: RunStatus
    sandbox_level: SandboxLevel
    sandbox_note: str = ""  # one line from CommandRunner.describe()
    trigger: str = "manual"  # "manual", "push", "nightly"
    tool_version: str = ""


class RunCounts(BaseModel):
    tests_total: int = 0
    tests_passed: int = 0
    tests_failed: int = 0
    tests_error: int = 0
    tests_skipped: int = 0
    tests_flaky: int = 0
    lines_valid: int = 0
    lines_covered: int = 0
    findings_total: int = 0  # findings seen in this run
    findings_new: int = 0  # first time this project has this fingerprint
    findings_known: int = 0
    findings_resolved: int = 0  # seen in the previous run, not in this one
    by_kind: dict[str, int] = Field(default_factory=dict)
    by_proof_level: dict[str, int] = Field(default_factory=dict)


class StoredFinding(Finding):
    is_new: bool = False
    first_run_id: int = 0
    last_run_id: int = 0


class RunReport(BaseModel):
    """Everything a report needs. Built by Store.build_report()."""

    run: RunInfo
    counts: RunCounts
    new_findings: list[StoredFinding] = Field(default_factory=list)
    known_findings: list[StoredFinding] = Field(default_factory=list)
    resolved_findings: list[StoredFinding] = Field(default_factory=list)
    not_tested: list[NotTested] = Field(default_factory=list)


class AuditEntry(BaseModel):
    id: int
    at: str
    actor: str  # "qa", "user", ...
    action: str  # for example "run.start"
    detail: dict[str, Any] = Field(default_factory=dict)


# --------------------------------------------------------------------------
# Configuration (qa.toml). The loader is in qa.config.
# --------------------------------------------------------------------------


class ProjectConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    language: str = "python"  # name of the language adapter


class TestsConfig(BaseModel):
    __test__ = False
    model_config = ConfigDict(extra="forbid")

    command: list[str] | None = None  # replaces the adapter's default test command
    rerun_failed: int = 2  # how many more times a failed test is run alone
    timeout_s: int = 1800


class ScannersConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: list[str] = Field(default_factory=lambda: ["opengrep", "osv-scanner", "betterleaks"])
    timeout_s: int = 900
    # Replace the default command of a scanner. Placeholders: {src} and {out}.
    commands: dict[str, list[str]] = Field(default_factory=dict)


class SandboxConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # "podman": rootless container, no network. "none": run on the host.
    # There is no automatic fallback from "podman" to "none".
    backend: Literal["podman", "none"] = "podman"
    image: str | None = None  # container image that already holds the test tools
    gvisor: Literal["auto", "on", "off"] = "auto"
    memory: str = "2g"
    cpus: float = 2.0
    pids_limit: int = 512


# Room in the window for the fixed part of a prompt and for the question.
PROMPT_RESERVE_TOKENS = 700


class LlmConfig(BaseModel):
    """The local model (PLAN.md, section 7, Phase 2). Off by default."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    # Only "ollama" is known in this version.
    backend: Literal["ollama"] = "ollama"
    # The model server. It must be on this machine: another address is refused.
    base_url: str = "http://127.0.0.1:11434"
    model: str = ""  # for example "qwen2.5-coder:7b"
    # The window that the server must use. A prompt that does not fit is
    # refused. It is never sent in a cut form.
    context_tokens: int = Field(default=4096, ge=1024, le=262144)
    # How much evidence the model gets with one question. Less is faster.
    prompt_tokens: int = Field(default=1500, ge=200, le=200000)
    max_output_tokens: int = Field(default=250, ge=16, le=8192)
    timeout_s: int = Field(default=900, ge=1, le=86400)

    @model_validator(mode="after")
    def _evidence_fits_the_window(self) -> LlmConfig:
        needed = self.prompt_tokens + self.max_output_tokens + PROMPT_RESERVE_TOKENS
        if needed > self.context_tokens:
            raise ValueError(
                "context_tokens must be at least prompt_tokens + max_output_tokens + "
                f"{PROMPT_RESERVE_TOKENS} (that is {needed} here)"
            )
        return self


class ApiConfig(BaseModel):
    """API tests against a test copy of your app (PLAN.md, section 7, Phase 3). Off by default.

    WHERE the requests go is not said here. It is in the scope file, which
    is yours and is not read from the commit.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    # Files in the commit: the contract (OpenAPI 3, JSON) and your examples.
    contract: str | None = None
    examples: str | None = None
    # The command that starts the test copy of your app, in the clean copy of the commit.
    # Not set: the test system is already running.
    start: list[str] | None = None
    ready_path: str = "/"  # the tool waits until this path gives an answer
    start_timeout_s: int = Field(default=60, ge=1, le=600)
    request_timeout_s: float = Field(default=10.0, gt=0, le=300)
    slow_s: float = Field(default=2.0, gt=0, le=300)  # a slower answer is a finding
    replay: int = Field(default=3, ge=0, le=10)  # how often a failing request is sent again
    # Sent with every request. A value can use ${QA_TEST_...} from the environment.
    headers: dict[str, str] = Field(default_factory=dict)


class WebConfig(BaseModel):
    """The website check: pages, links and safety headers of your own site. Off by default.

    WHERE the site is comes from the scope file, like for the API tests.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    pages: list[str] = Field(default_factory=lambda: ["/"])  # where the walk starts
    max_pages: int = Field(default=30, ge=1, le=500)
    # The command that starts the test copy of the site. Not set: it is already running.
    start: list[str] | None = None
    start_timeout_s: int = Field(default=60, ge=1, le=600)
    request_timeout_s: float = Field(default=10.0, gt=0, le=300)
    slow_s: float = Field(default=3.0, gt=0, le=300)
    # Open the pages in a headless browser (Edge, Chrome or Chromium on this machine).
    browser: bool = True
    browser_pages: int = Field(default=5, ge=1, le=50)  # how many pages the browser opens
    devices: list[Literal["desktop", "tablet", "phone"]] = Field(default_factory=lambda: ["desktop", "phone"])
    # Words or phrases that some page must show, for example ["Contact", "Prices"].
    expect: list[str] = Field(default_factory=list)
    # Ask for files that must never be public (.env, .git). Only your own site is asked.
    private_files: bool = True


class CodeConfig(BaseModel):
    """The built-in code audit for Python (qa.codecheck): lines that are often a security problem."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False


class MutationConfig(BaseModel):
    """The mutation step (PLAN.md, section 7, Phase 5). Off by default.

    It makes one small change to your code, runs the tests, and looks if a
    test notices. No model is used. It is slow, so it has a time limit.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    nightly_only: bool = True  # only in a run that the nightly timer started
    minutes: int = Field(default=20, ge=1, le=600)  # the time limit of the step in one run
    max_mutants: int = Field(default=50, ge=1, le=5000)  # how many changes are tried in one run at most
    # Only files whose path starts with one of these. Empty: every file that the tests run.
    paths: list[str] = Field(default_factory=list)


class NotifyConfig(BaseModel):
    """A push message when a queued or nightly run ends. Off until an address is set."""

    model_config = ConfigDict(extra="forbid")

    # The address of your ntfy topic, for example "https://ntfy.sh/a-long-secret-name".
    ntfy_url: str = ""


class QaConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: ProjectConfig
    tests: TestsConfig = Field(default_factory=TestsConfig)
    scanners: ScannersConfig = Field(default_factory=ScannersConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    llm: LlmConfig = Field(default_factory=LlmConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    mutation: MutationConfig = Field(default_factory=MutationConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    code: CodeConfig = Field(default_factory=CodeConfig)


# --------------------------------------------------------------------------
# Review list and run history (Phase 2)
# --------------------------------------------------------------------------


class ReviewChoice(StrEnum):
    """What you decide about one finding in the review list."""

    ACCEPT = "accept"  # yes, this is real
    REJECT = "reject"  # no, with a reason from a fixed list
    LATER = "later"  # not now: the item goes to the end of the list


class ReviewDecision(BaseModel):
    fingerprint: str
    decision: ReviewChoice
    reason: str = ""  # for REJECT: one of the fixed reasons
    decided_at: str = ""


class FlakyTest(BaseModel):
    """How often one test was flaky in the runs that were looked at."""

    test_id: str
    times_flaky: int
    last_run_id: int  # the newest run in which it was flaky
