from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ProofLevel(StrEnum):
    IDEA = 'idea'
    TOOL_REPORTED = 'tool_reported'
    REPRODUCED = 'reproduced'
    CONFIRMED = 'confirmed'


PROOF_RANK: dict[ProofLevel, int] = {
    ProofLevel.IDEA: 0,
    ProofLevel.TOOL_REPORTED: 1,
    ProofLevel.REPRODUCED: 2,
    ProofLevel.CONFIRMED: 3,
}


class FindingKind(StrEnum):
    TEST_FAILURE = 'test_failure'
    FLAKY_TEST = 'flaky_test'
    SAST = 'sast'
    DEPENDENCY = 'dependency'
    SECRET = 'secret'
    API = 'api'
    MUTANT = 'mutant'
    WEB = 'web'


class Severity(StrEnum):
    CRITICAL = 'critical'
    HIGH = 'high'
    MEDIUM = 'medium'
    LOW = 'low'
    INFO = 'info'
    UNKNOWN = 'unknown'


SEVERITY_RANK: dict[Severity, int] = {
    Severity.CRITICAL: 5,
    Severity.HIGH: 4,
    Severity.MEDIUM: 3,
    Severity.LOW: 2,
    Severity.INFO: 1,
    Severity.UNKNOWN: 0,
}


class TestOutcome(StrEnum):
    __test__ = False

    PASSED = 'passed'
    FAILED = 'failed'
    ERROR = 'error'
    SKIPPED = 'skipped'
    FLAKY = 'flaky'


class SandboxLevel(StrEnum):
    NONE = 'none'
    BASIC = 'basic'
    GVISOR = 'gvisor'
    MICROVM = 'microvm'


class Profile(StrEnum):
    NONE = 'none'
    CPU_SMALL = 'cpu-small'
    GPU_8_12 = 'gpu-8-12'
    GPU_16 = 'gpu-16'
    GPU_24 = 'gpu-24'
    GPU_48_PLUS = 'gpu-48+'


PROFILE_RANK: dict[Profile, int] = {
    Profile.NONE: 0,
    Profile.CPU_SMALL: 1,
    Profile.GPU_8_12: 2,
    Profile.GPU_16: 3,
    Profile.GPU_24: 4,
    Profile.GPU_48_PLUS: 5,
}


class RunStatus(StrEnum):
    RUNNING = 'running'
    FINISHED = 'finished'
    FAILED = 'failed'


class JobStatus(StrEnum):
    QUEUED = 'queued'
    CLAIMED = 'claimed'
    DONE = 'done'
    FAILED = 'failed'


class TestResult(BaseModel):
    __test__ = False

    test_id: str
    outcome: TestOutcome
    duration_s: float = 0.0
    message: str = ''
    exception_type: str = ''
    top_frame: str = ''


class CoverageFile(BaseModel):
    path: str
    lines_valid: int
    lines_covered: int


class Finding(BaseModel):
    fingerprint: str
    kind: FindingKind
    tool: str
    rule_id: str
    severity: Severity = Severity.UNKNOWN
    path: str = ''
    line: int | None = None
    message: str = ''
    snippet: str | None = None
    proof_level: ProofLevel = ProofLevel.TOOL_REPORTED
    former: str = Field(default='', exclude=True)


class NotTested(BaseModel):
    area: str
    reason: str


class JobNeeds(BaseModel):
    profile: Profile = Profile.NONE
    capabilities: list[str] = Field(default_factory=list)


class Job(BaseModel):
    id: int
    kind: str
    payload: dict[str, Any] = Field(default_factory=dict)
    needs: JobNeeds = Field(default_factory=JobNeeds)
    status: JobStatus = JobStatus.QUEUED
    created_at: str = ''
    claimed_at: str | None = None
    claimed_by: str | None = None
    finished_at: str | None = None
    error: str | None = None


class WaitingJob(BaseModel):
    job: Job
    reason: str


class RunInfo(BaseModel):
    id: int
    project: str
    commit_sha: str
    started_at: str
    finished_at: str | None = None
    status: RunStatus
    sandbox_level: SandboxLevel
    sandbox_note: str = ''
    trigger: str = 'manual'
    tool_version: str = ''


class RunCounts(BaseModel):
    tests_total: int = 0
    tests_passed: int = 0
    tests_failed: int = 0
    tests_error: int = 0
    tests_skipped: int = 0
    tests_flaky: int = 0
    lines_valid: int = 0
    lines_covered: int = 0
    findings_total: int = 0
    findings_new: int = 0
    findings_known: int = 0
    findings_resolved: int = 0
    by_kind: dict[str, int] = Field(default_factory=dict)
    by_proof_level: dict[str, int] = Field(default_factory=dict)


class StoredFinding(Finding):
    is_new: bool = False
    first_run_id: int = 0
    last_run_id: int = 0


class RunReport(BaseModel):
    run: RunInfo
    counts: RunCounts
    new_findings: list[StoredFinding] = Field(default_factory=list)
    known_findings: list[StoredFinding] = Field(default_factory=list)
    resolved_findings: list[StoredFinding] = Field(default_factory=list)
    not_tested: list[NotTested] = Field(default_factory=list)


class AuditEntry(BaseModel):
    id: int
    at: str
    actor: str
    action: str
    detail: dict[str, Any] = Field(default_factory=dict)


class ProjectConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    name: str
    language: str = 'python'


class TestsConfig(BaseModel):
    __test__ = False
    model_config = ConfigDict(extra='forbid')

    command: list[str] | None = None
    rerun_failed: int = 2
    timeout_s: int = 1800


class ScannersConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    enabled: list[str] = Field(default_factory=lambda: ['opengrep', 'osv-scanner', 'betterleaks'])
    timeout_s: int = 900
    commands: dict[str, list[str]] = Field(default_factory=dict)


class SandboxConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    backend: Literal['podman', 'none'] = 'podman'
    image: str | None = None
    gvisor: Literal['auto', 'on', 'off'] = 'auto'
    memory: str = '2g'
    cpus: float = 2.0
    pids_limit: int = 512


PROMPT_RESERVE_TOKENS = 700


class LlmConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    enabled: bool = False
    backend: Literal['ollama'] = 'ollama'
    base_url: str = 'http://127.0.0.1:11434'
    model: str = ''
    context_tokens: int = Field(default=4096, ge=1024, le=262144)
    prompt_tokens: int = Field(default=1500, ge=200, le=200000)
    max_output_tokens: int = Field(default=250, ge=16, le=8192)
    timeout_s: int = Field(default=900, ge=1, le=86400)

    @model_validator(mode='after')
    def _evidence_fits_the_window(self) -> LlmConfig:
        needed = self.prompt_tokens + self.max_output_tokens + PROMPT_RESERVE_TOKENS
        if needed > self.context_tokens:
            raise ValueError(
                'context_tokens must be at least prompt_tokens + max_output_tokens + '
                f'{PROMPT_RESERVE_TOKENS} (that is {needed} here)'
            )
        return self


class ApiConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    enabled: bool = False
    contract: str | None = None
    examples: str | None = None
    start: list[str] | None = None
    ready_path: str = '/'
    start_timeout_s: int = Field(default=60, ge=1, le=600)
    request_timeout_s: float = Field(default=10.0, gt=0, le=300)
    slow_s: float = Field(default=2.0, gt=0, le=300)
    replay: int = Field(default=3, ge=0, le=10)
    headers: dict[str, str] = Field(default_factory=dict)


class WebConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    enabled: bool = False
    pages: list[str] = Field(default_factory=lambda: ['/'])
    max_pages: int = Field(default=30, ge=1, le=500)
    start: list[str] | None = None
    start_timeout_s: int = Field(default=60, ge=1, le=600)
    request_timeout_s: float = Field(default=10.0, gt=0, le=300)
    slow_s: float = Field(default=3.0, gt=0, le=300)
    browser: bool = True
    browser_pages: int = Field(default=5, ge=1, le=50)
    devices: list[Literal['desktop', 'tablet', 'phone']] = Field(default_factory=lambda: ['desktop', 'phone'])
    expect: list[str] = Field(default_factory=list)
    private_files: bool = True


class CodeConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    enabled: bool = False


class MutationConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    enabled: bool = False
    nightly_only: bool = True
    minutes: int = Field(default=20, ge=1, le=600)
    max_mutants: int = Field(default=50, ge=1, le=5000)
    paths: list[str] = Field(default_factory=list)


class NotifyConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    ntfy_url: str = ''


class QaConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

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


class ReviewChoice(StrEnum):
    ACCEPT = 'accept'
    REJECT = 'reject'
    LATER = 'later'


class ReviewDecision(BaseModel):
    fingerprint: str
    decision: ReviewChoice
    reason: str = ''
    decided_at: str = ''


class FlakyTest(BaseModel):
    test_id: str
    times_flaky: int
    last_run_id: int
