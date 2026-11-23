"""Tests for the parts around the store and the adapter: masking, SARIF,
scanners, sandbox, self-checks, config, doctor, report, checkout, pipeline."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from qa import doctor
from qa.checkout import CheckoutError, clean_checkout
from qa.config import ConfigError, default_config_text, load_config, write_default_config
from qa.models import (
    FindingKind,
    NotTested,
    Profile,
    ProofLevel,
    RunCounts,
    RunInfo,
    RunReport,
    RunStatus,
    SandboxConfig,
    SandboxLevel,
    Severity,
    StoredFinding,
    TestOutcome,
    TestResult,
)
from qa.paths import QaPaths
from qa.pipeline import classify_reruns, run_pipeline
from qa.redact import MASK_TEXT, SecretMask
from qa.report import render_html, render_markdown, write_reports
from qa.runner import EXIT_NOT_FOUND, EXIT_TIMEOUT, CommandResult, RunnerError
from qa.sandbox import HostRunner, PodmanRunner, make_runner
from qa.sarif import normalise_path, parse_sarif
from qa.scanners import get_spec, run_scanner
from qa.selfcheck import run_self_checks

SECRET = "AKIAFAKESECRET1234567890"


def sarif(results: list[dict], rules: list[dict] | None = None) -> str:
    return json.dumps({"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "t", "rules": rules or []}}, "results": results}]})


def result(rule: str, uri: str, line: int, text: str = "msg", **extra: object) -> dict:
    region: dict = {"startLine": line}
    region.update(extra.pop("region", {}))  # type: ignore[arg-type]
    return {"ruleId": rule, "message": {"text": text},
            "locations": [{"physicalLocation": {"artifactLocation": {"uri": uri}, "region": region}}], **extra}


# ------------------------------------------------------------------ redact


def test_mask_replaces_long_secrets_and_hides_them() -> None:
    mask = SecretMask([SECRET, "abc", SECRET + "-LONGER"])
    assert mask.mask(f"key={SECRET}-LONGER and {SECRET}") == f"key={MASK_TEXT} and {MASK_TEXT}"
    assert mask.mask("abc stays") == "abc stays"  # too short to be a secret
    assert SECRET not in repr(mask) and SECRET not in str(mask)
    assert SecretMask().mask("same") == "same"


# ------------------------------------------------------------------- sarif


def test_paths_never_leave_the_project(tmp_path: Path) -> None:
    assert normalise_path("./src/a.py", tmp_path) == "src/a.py"
    assert normalise_path("src\\a.py", tmp_path) == "src/a.py"
    assert normalise_path((tmp_path / "src" / "a.py").as_uri(), tmp_path) == "src/a.py"
    assert ".." not in normalise_path("../../etc/passwd", tmp_path)


def test_sast_findings_get_severity_and_stable_ids(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("x = 1\neval(y)\n\neval(y)\n", encoding="utf-8")
    file = tmp_path / "r.sarif"
    file.write_text(sarif([
        result("no-eval", "app.py", 2, level="error"),
        result("no-eval", "app.py", 4, properties={"security-severity": "9.8"}),
    ]), encoding="utf-8")
    first = parse_sarif(file, tmp_path, "opengrep", FindingKind.SAST).findings
    assert [(f.line, f.severity) for f in first] == [(2, Severity.HIGH), (4, Severity.CRITICAL)]
    assert first[0].fingerprint != first[1].fingerprint  # same text, second occurrence

    # A new line above moves both findings. The IDs stay the same.
    (tmp_path / "app.py").write_text("# new\nx = 1\neval(y)\n\neval(y)\n", encoding="utf-8")
    file.write_text(sarif([result("no-eval", "app.py", 3), result("no-eval", "app.py", 5)]), encoding="utf-8")
    second = parse_sarif(file, tmp_path, "opengrep", FindingKind.SAST).findings
    assert [f.fingerprint for f in second] == [f.fingerprint for f in first]


def test_a_secret_is_in_no_finding_field(tmp_path: Path) -> None:
    (tmp_path / "cfg.py").write_text(f'KEY = "{SECRET}"\n', encoding="utf-8")
    file = tmp_path / "r.sarif"
    file.write_text(sarif([result(
        "aws-key", "cfg.py", 1, f"found {SECRET}",
        region={"startColumn": 8, "endColumn": 8 + len(SECRET), "snippet": {"text": SECRET}},
    )]), encoding="utf-8")
    parsed = parse_sarif(file, tmp_path, "betterleaks", FindingKind.SECRET)
    assert SECRET in parsed.secret_strings
    finding = parsed.findings[0]
    assert finding.snippet is None
    assert SECRET not in finding.model_dump_json()


def test_broken_sarif_is_refused(tmp_path: Path) -> None:
    file = tmp_path / "r.sarif"
    file.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="not valid JSON"):
        parse_sarif(file, tmp_path, "t", FindingKind.SAST)
    file.write_text('{"runs": 3}', encoding="utf-8")
    with pytest.raises(ValueError, match="not a SARIF file"):
        parse_sarif(file, tmp_path, "t", FindingKind.SAST)


# ---------------------------------------------------------------- scanners

FAKE_SCANNER = """
import sys, json
mode, out = sys.argv[1], sys.argv[2]
if mode == "fail": sys.exit(7)
if mode == "silent": sys.exit(0)
json.dump({"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "f"}}, "results": [
  {"ruleId": "r1", "message": {"text": "m"}, "locations": [{"physicalLocation":
    {"artifactLocation": {"uri": "a.py"}, "region": {"startLine": 1}}}]}]}]}, open(out, "w"))
sys.exit(1)
"""


@pytest.mark.parametrize(
    ("mode", "findings", "reason"),
    [("ok", 1, ""), ("fail", 0, "exit code 7"), ("silent", 0, "did not write a result file")],
)
def test_run_scanner(tmp_path: Path, mode: str, findings: int, reason: str) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_text("x\n", encoding="utf-8")
    script = tmp_path / "fake.py"
    script.write_text(FAKE_SCANNER, encoding="utf-8")
    spec = get_spec("opengrep", {"opengrep": [sys.executable, str(script), mode, "{out}"]})
    output = run_scanner(spec, src, HostRunner(), tmp_path / "out", 60)
    assert len(output.findings) == findings
    assert (reason in output.not_tested[0].reason) if reason else not output.not_tested


def test_a_missing_scanner_is_not_tested_not_a_crash(tmp_path: Path) -> None:
    spec = get_spec("gitleaks", {"gitleaks": ["qa-no-such-program-xyz", "{src}"]})
    output = run_scanner(spec, tmp_path, HostRunner(), tmp_path / "out", 60)
    assert output.findings == []
    assert output.not_tested == [NotTested(area="secret scan", reason="gitleaks is not installed in the sandbox.")]


def test_unknown_scanner_name() -> None:
    with pytest.raises(KeyError, match="Known scanners"):
        get_spec("nope")


# ----------------------------------------------------------------- sandbox


def test_host_runner_gives_a_clean_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QA_HOST_TOKEN", "do-not-leak")
    code = "import os; print(os.environ.get('QA_HOST_TOKEN'), os.environ.get('GIVEN'))"
    res = HostRunner().run([sys.executable, "-c", code], cwd=tmp_path, env={"GIVEN": "yes"})
    assert res.exit_code == 0
    assert res.stdout.split() == ["None", "yes"]


def test_host_runner_missing_program_exit_code_and_timeout(tmp_path: Path) -> None:
    runner = HostRunner()
    assert runner.run(["qa-no-such-program-xyz"], cwd=tmp_path).exit_code == EXIT_NOT_FOUND
    assert runner.run([sys.executable, "-c", "raise SystemExit(3)"], cwd=tmp_path).exit_code == 3
    slow = runner.run([sys.executable, "-c", "import time; time.sleep(60)"], cwd=tmp_path, timeout_s=1)
    assert slow.timed_out and slow.exit_code == EXIT_TIMEOUT
    assert runner.level is SandboxLevel.NONE and "not isolated" in runner.describe()
    with pytest.raises(RunnerError):
        runner.run([sys.executable], cwd=tmp_path, env={"BAD NAME": "x"})


def podman(tmp_path: Path, starter, **kw: object) -> PodmanRunner:  # type: ignore[no-untyped-def]
    return PodmanRunner(SandboxConfig(image="img:1"), starter=starter, allow_root=True, **kw)  # type: ignore[arg-type]


@pytest.mark.skipif(os.name == "nt", reason="the podman sandbox is Linux only: Windows paths cannot be mounted")
def test_podman_command_line_is_locked_down(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def starter(argv: list[str], timeout_s: int) -> CommandResult:
        calls.append(argv)
        return CommandResult(argv=argv, exit_code=0, stdout="ok")

    out = tmp_path / "out"
    out.mkdir()
    res = podman(tmp_path, starter, use_gvisor=True).run(["pytest", "-q"], cwd=tmp_path, writable_dirs=[out], env={"A": "1"})
    argv = calls[0]
    text = " ".join(argv)
    for needed in ("--rm", "--network none", "--read-only", "--cap-drop all", "--security-opt no-new-privileges",
                   "--runtime runsc", f"--volume {tmp_path}:{tmp_path}:ro", f"--volume {out}:{out}:rw",
                   f"--workdir {tmp_path}", "--env A=1"):
        assert needed in text
    assert argv[-3:] == ["img:1", "pytest", "-q"]
    assert res.argv == ["pytest", "-q"]
    assert "docker.sock" not in text and "--privileged" not in text


@pytest.mark.skipif(os.name == "nt", reason="the podman sandbox is Linux only: Windows paths cannot be mounted")
def test_podman_refuses_bad_input_and_reports_its_own_failure(tmp_path: Path) -> None:
    def broken(argv: list[str], timeout_s: int) -> CommandResult:
        return CommandResult(argv=argv, exit_code=125, stderr="no such image")

    with pytest.raises(RunnerError, match="could not start the container"):
        podman(tmp_path, broken).run(["x"], cwd=tmp_path)
    with pytest.raises(RunnerError, match="existing absolute path"):
        podman(tmp_path, broken).run(["x"], cwd=tmp_path / "missing")
    with pytest.raises(RunnerError, match="image"):
        PodmanRunner(SandboxConfig(), allow_root=True)


def test_make_runner_never_falls_back_to_the_host() -> None:
    assert isinstance(make_runner(SandboxConfig(backend="none")), HostRunner)
    with pytest.raises(RunnerError):
        make_runner(SandboxConfig(backend="podman", image="img:1"), which=lambda name: None)


# --------------------------------------------------------------- selfcheck


class FakeSandbox:
    level = SandboxLevel.BASIC

    def __init__(self, net_out: str, leak: bool) -> None:
        self.net_out, self.leak = net_out, leak

    def run(self, argv, *, cwd, writable_dirs=(), readonly_dirs=(), timeout_s=600, env=None):  # type: ignore[no-untyped-def]
        if argv[0] == "cat":
            out = Path(argv[1]).read_text(encoding="utf-8") if self.leak else ""
            return CommandResult(argv=list(argv), exit_code=0 if self.leak else 1, stdout=out)
        return CommandResult(argv=list(argv), exit_code=0, stdout=self.net_out)

    def describe(self) -> str:
        return "fake"


def test_self_checks_pass_fail_and_not_applicable(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    good = run_self_checks(FakeSandbox("QA_NET_CLOSED\n", leak=False), scratch)
    assert [c.passed for c in good] == [True, True]
    bad = run_self_checks(FakeSandbox("QA_NET_OPEN connect\nQA_NET_CLOSED\n", leak=True), scratch)
    assert [c.passed for c in bad] == [False, False]
    assert list(tmp_path.glob("qa-selfcheck-*")) == []  # the test secret file is removed
    host = run_self_checks(HostRunner(), scratch)
    assert all(not c.applicable and not c.passed for c in host)


# ------------------------------------------------------------------ config


def test_config_template_loads_and_errors_are_simple(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="qa init"):
        load_config(tmp_path)
    write_default_config(tmp_path, 'my "app"')
    assert load_config(tmp_path).project.name == 'my "app"'
    with pytest.raises(ConfigError, match="already exists"):
        write_default_config(tmp_path, "x")
    (tmp_path / "qa.toml").write_text(default_config_text("x") + "\n[extra]\na = 1\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="not a known setting"):
        load_config(tmp_path)
    (tmp_path / "qa.toml").write_text("[project", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid TOML"):
        load_config(tmp_path)


# ------------------------------------------------------------------ doctor


def machine(**kw: object) -> doctor.Probes:
    tools = set(kw.pop("tools", ()))  # type: ignore[arg-type]
    base: dict = dict(which=lambda n: n if n in tools else None, os_name=lambda: "Linux", cpu_cores=lambda: 8,
                      ram_gb=lambda: 32.0, vram_gb=lambda: None, has_kvm=lambda: False, is_root=lambda: False)
    base.update({k: (lambda v=v: v) for k, v in kw.items()})
    return doctor.Probes(**base)


def test_doctor_profiles_and_features() -> None:
    assert doctor.collect(machine(ram_gb=8.0)).profile is Profile.NONE
    assert doctor.collect(machine()).profile is Profile.CPU_SMALL
    assert doctor.collect(machine(vram_gb=12.0)).profile is Profile.GPU_8_12
    strong = doctor.collect(machine(vram_gb=24.0, has_kvm=True, tools=["git", "podman", "runsc"]))
    assert strong.profile is Profile.GPU_24
    assert {"container", "gvisor", "kvm", "gpu"} <= set(strong.capabilities)

    weak = doctor.collect(machine(os_name="Windows", cpu_cores=2, ram_gb=4.0, is_root=True))
    text = doctor.render_text(weak)
    assert "[OFF] Tests and scanners in a container" in text and "needs Linux" in text
    assert "[OFF] MicroVM features" in text
    assert "You are root" in text and "below about 4 cores" in text and "git is not installed" in text


# ------------------------------------------------------------------ report

EVIL = '<script>alert(1)</script> [x](http://evil) ![i](http://e) | `tick` </details>\n# head'


def make_report(findings: list[StoredFinding], not_tested: list[NotTested] | None = None, lines: int = 0) -> RunReport:
    return RunReport(
        run=RunInfo(id=7, project="demo", commit_sha="a" * 40, started_at="2026-11-23T10:00:00Z",
                    status=RunStatus.FINISHED, sandbox_level=SandboxLevel.NONE, sandbox_note="sandbox: none"),
        counts=RunCounts(tests_total=3, tests_passed=1, tests_failed=1, tests_flaky=1, findings_new=len(findings),
                         lines_valid=lines, lines_covered=lines // 2),
        new_findings=findings, not_tested=not_tested or [],
    )


def finding(kind: FindingKind, proof: ProofLevel, **kw: object) -> StoredFinding:
    data: dict = dict(fingerprint="f" + kind.value + proof.value, kind=kind, tool="tool", rule_id="rule",
                      path="a.py", line=3, message="message", proof_level=proof, is_new=True)
    data.update(kw)
    return StoredFinding(**data)


def test_report_escapes_untrusted_text() -> None:
    rep = make_report([finding(FindingKind.SAST, ProofLevel.TOOL_REPORTED, message=EVIL, rule_id=EVIL, path=EVIL)],
                      [NotTested(area=EVIL, reason=EVIL)])
    page = render_html(rep)
    assert "<script>" not in page and "</details> " not in page.replace("</details>\n", "")
    assert "&lt;script&gt;" in page and "Content-Security-Policy" in page
    md = render_markdown(rep)
    assert "[x](http" not in md and "![i]" not in md and "<script>" not in md
    assert "\n# head" not in md
    assert all(line.count("|") - line.count("\\|") <= 3 for line in md.splitlines())


def test_the_word_bug_needs_proof_and_a_secret_shows_no_text() -> None:
    unproven = make_report([finding(FindingKind.SAST, ProofLevel.TOOL_REPORTED),
                            finding(FindingKind.TEST_FAILURE, ProofLevel.TOOL_REPORTED)])
    for text in (render_markdown(unproven), render_html(unproven)):
        assert "What: bug" not in text and "(bug)" not in text and "</b> bug" not in text
        assert "reported by a tool" in text and "not isolated" in text
        assert "Everything that was planned for this run was run." in text
        assert "not measured" in text
    proven = render_markdown(make_report([finding(FindingKind.TEST_FAILURE, ProofLevel.REPRODUCED)], lines=10))
    assert "reproduced failure \\(bug\\)" in proven and "50.0%" in proven
    secret = make_report([finding(FindingKind.SECRET, ProofLevel.TOOL_REPORTED, message=SECRET, snippet=SECRET)])
    assert SECRET not in render_markdown(secret) + render_html(secret)


def test_write_reports_makes_four_files(tmp_path: Path) -> None:
    md, page = write_reports(make_report([]), tmp_path / "reports")
    names = sorted(p.name for p in (tmp_path / "reports").iterdir())
    assert names == ["latest.html", "latest.md", "run-7.html", "run-7.md"]
    assert md.read_text(encoding="utf-8") == (tmp_path / "reports" / "latest.md").read_text(encoding="utf-8")
    assert page.name == "run-7.html"


# ---------------------------------------------------------------- pipeline


def tr(outcome: TestOutcome, exc: str = "AssertionError") -> TestResult:
    return TestResult(test_id="t::a", outcome=outcome, exception_type=exc)


def test_only_a_clean_repeat_counts_as_reproduced() -> None:
    first = tr(TestOutcome.FAILED)
    assert classify_reruns(first, [tr(TestOutcome.FAILED)] * 2)[:2] == (TestOutcome.FAILED, ProofLevel.REPRODUCED)
    assert classify_reruns(first, [tr(TestOutcome.FAILED), tr(TestOutcome.PASSED)])[0] is TestOutcome.FLAKY
    # A rerun that could not run (no error type) is not a reproduction.
    assert classify_reruns(first, [tr(TestOutcome.ERROR, "")]) == (TestOutcome.FAILED, ProofLevel.TOOL_REPORTED, True)
    assert classify_reruns(first, [tr(TestOutcome.FAILED, "KeyError")])[1] is ProofLevel.TOOL_REPORTED
    assert classify_reruns(first, []) == (TestOutcome.FAILED, ProofLevel.TOOL_REPORTED, False)


# ------------------------------------------------- checkout and end to end

ENV_SECRET = "ENVFILE-PASSWORD-99887766"


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        capture_output=True, text=True, check=True,
    )
    return done.stdout


SCAN_SAST = """
import json, sys
json.dump({"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "s"}}, "results": [
  {"ruleId": "no-eval", "level": "error", "message": {"text": "eval is dangerous"}, "locations": [
    {"physicalLocation": {"artifactLocation": {"uri": "calc.py"}, "region": {"startLine": 5}}}]}]}]}, open(sys.argv[1], "w"))
"""
SCAN_SECRET = """
import json, sys
json.dump({"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "s"}}, "results": [
  {"ruleId": "aws-key", "message": {"text": "secret"}, "locations": [{"physicalLocation": {
    "artifactLocation": {"uri": "settings.py"}, "region": {"startLine": 1, "startColumn": 8, "endColumn": %d}}}]}]}]},
  open(sys.argv[1], "w"))
""" % (8 + len(SECRET))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    counter = (tmp_path / "counter.txt").as_posix()
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n\ndef run(text):\n    return eval(text)\n", encoding="utf-8")
    (repo / "settings.py").write_text(f'KEY = "{SECRET}"\n', encoding="utf-8")
    (repo / "scan_sast.py").write_text(SCAN_SAST, encoding="utf-8")
    (repo / "scan_secret.py").write_text(SCAN_SECRET, encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(f'''
import pathlib
from calc import add
from settings import KEY

def test_ok():
    assert add(1, 2) == 3

def test_always_fails():
    assert add(1, 1) == 3, "wrong sum " + KEY

def test_flaky():
    counter = pathlib.Path({counter!r})
    if not counter.exists():
        counter.write_text("1")
        assert False, "first run fails"
''', encoding="utf-8")
    py = json.dumps(sys.executable)
    (repo / "qa.toml").write_text(f"""
[project]
name = "demo"
[tests]
command = [{py}, "-m", "pytest"]
[scanners]
enabled = ["opengrep", "betterleaks", "osv-scanner"]
[scanners.commands]
opengrep = [{py}, "{{src}}/scan_sast.py", "{{out}}"]
betterleaks = [{py}, "{{src}}/scan_secret.py", "{{out}}"]
osv-scanner = ["qa-no-such-program-xyz"]
[sandbox]
backend = "none"
""", encoding="utf-8")
    (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "first")
    (repo / ".env").write_text(f"PASSWORD={ENV_SECRET}\n", encoding="utf-8")
    (repo / "untracked.txt").write_text(ENV_SECRET, encoding="utf-8")
    return repo


def test_clean_checkout_takes_tracked_files_only(repo: Path, tmp_path: Path) -> None:
    dest = tmp_path / "copy"
    sha = clean_checkout(repo, "HEAD", dest)
    assert sha == git(repo, "rev-parse", "HEAD").strip()
    assert (dest / "calc.py").is_file()
    assert not (dest / ".env").exists() and not (dest / "untracked.txt").exists() and not (dest / ".git").exists()
    with pytest.raises(CheckoutError, match="not empty"):
        clean_checkout(repo, "HEAD", dest)
    with pytest.raises(CheckoutError, match="not a valid commit"):
        clean_checkout(repo, "--upload-pack=x", tmp_path / "c2")
    with pytest.raises(CheckoutError, match="not found"):
        clean_checkout(repo, "no-such-branch", tmp_path / "c3")
    with pytest.raises(CheckoutError, match="not a git repository"):
        clean_checkout(tmp_path / "counter-parent-not-a-repo", "HEAD", tmp_path / "c4") if False else \
            clean_checkout(Path(os.path.abspath(os.sep)), "HEAD", tmp_path / "c4")


def everything_stored(home: Path) -> str:
    conn = sqlite3.connect(home / "qa.sqlite")
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    rows = [repr(row) for t in tables for row in conn.execute(f'SELECT * FROM "{t}"')]
    conn.close()
    files = [p.read_text(encoding="utf-8", errors="replace") for p in (home / "reports").iterdir()]
    return "\n".join(rows + files)


def test_end_to_end_two_runs(repo: Path, tmp_path: Path) -> None:
    paths = QaPaths(home=tmp_path / "home")
    before = git(repo, "status", "--porcelain")

    first = run_pipeline(repo, paths)
    assert first.exit_code == 1, first.message
    assert first.report is not None
    c = first.report.counts
    assert (c.tests_total, c.tests_passed, c.tests_failed, c.tests_flaky) == (3, 1, 1, 1)
    assert c.lines_valid > 0
    by_kind = {f.kind: f for f in first.report.new_findings}
    assert set(by_kind) == {FindingKind.TEST_FAILURE, FindingKind.FLAKY_TEST, FindingKind.SAST, FindingKind.SECRET}
    assert by_kind[FindingKind.TEST_FAILURE].proof_level is ProofLevel.REPRODUCED
    assert by_kind[FindingKind.FLAKY_TEST].proof_level is ProofLevel.TOOL_REPORTED
    assert by_kind[FindingKind.SECRET].snippet is None and by_kind[FindingKind.SECRET].path == "settings.py"
    areas = {n.area for n in first.report.not_tested}
    assert {"dependency scan", "sandbox self-checks"} <= areas

    second = run_pipeline(repo, paths)
    assert second.exit_code == 0, second.message
    assert second.report is not None
    assert second.report.counts.findings_new == 0
    assert second.report.counts.findings_known == 3  # the flaky test passed this time
    assert [f.kind for f in second.report.resolved_findings] == [FindingKind.FLAKY_TEST]

    stored = everything_stored(paths.home)
    assert SECRET not in stored  # also not through the failing test's message
    assert ENV_SECRET not in stored
    assert "[masked secret]" in stored
    assert "not isolated" in stored
    assert git(repo, "status", "--porcelain") == before  # nothing written into the project
    assert list(paths.work.iterdir()) == []  # the clean copies are removed


def test_pipeline_gives_one_sentence_for_expected_errors(tmp_path: Path) -> None:
    result = run_pipeline(tmp_path, QaPaths(home=tmp_path / "home"))
    assert result.exit_code == 2 and "qa init" in result.message
