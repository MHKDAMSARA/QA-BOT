"""End to end: two real runs on a real git repository.

Real checkout, real pytest, real store and reports. The two scanners are
small fake programs (no real scanner is installed here). The sandbox
backend is "none".
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from qa.cli import app
from qa.models import FindingKind, ProofLevel, RunStatus, TestOutcome
from qa.paths import default_paths
from qa.pipeline import run_pipeline
from qa.redact import MASK_TEXT
from qa.store import Store
from tests.test_checkout import git, make_repo
from tests.test_pipeline import dump_store

FAKE_SECRET = "qa-fake-token-4f7a91c2e8b35d60"  # in a tracked file
ENV_SECRET = "env-password-71c0aa93e5d2"  # only in the untracked .env

QA_TOML = """\
[project]
name = "e2e-demo"
[tests]
command = [{python}, "-m", "pytest"]
rerun_failed = 2
[scanners]
enabled = ["opengrep", "betterleaks"]
[scanners.commands]
opengrep = [{python}, "{{src}}/tools/fake_scan.py", "sast", "{{src}}", "{{out}}"]
betterleaks = [{python}, "{{src}}/tools/fake_scan.py", "secret", "{{src}}", "{{out}}"]
[sandbox]
backend = "none"
"""

TEST_FILE = """\
from pathlib import Path

from app import settings

COUNTER = Path({counter})


def test_runs_in_a_clean_copy():
    assert not Path(".env").exists()


def test_always_fails():
    assert settings.API_TOKEN == "expected"


def test_fails_only_the_first_time():
    if not COUNTER.exists():
        COUNTER.write_text("1", encoding="utf-8")
        raise RuntimeError("first run")
"""

# Writes a SARIF file with one result about line 1 of app/settings.py.
FAKE_SCANNER = """\
import json
import sys
from pathlib import Path

kind, src, out = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
line = (src / "app" / "settings.py").read_text(encoding="utf-8").splitlines()[0]
if kind == "secret":
    rule, text, snippet = "fake.token", "A token was found.", line.split('"')[1]
else:
    rule, text, snippet = "fake.hardcoded-value", "A value is written in the code: " + line, line
region = {"startLine": 1, "snippet": {"text": snippet}}
location = {"physicalLocation": {"artifactLocation": {"uri": "app/settings.py"}, "region": region}}
result = {"ruleId": rule, "level": "warning", "message": {"text": text}, "locations": [location]}
run = {"tool": {"driver": {"name": "fake", "rules": []}}, "results": [result]}
out.write_text(json.dumps({"version": "2.1.0", "runs": [run]}), encoding="utf-8")
"""


def _make_project(project: Path, counter: Path) -> None:
    python = json.dumps(sys.executable)
    files = {
        "qa.toml": QA_TOML.format(python=python),
        "app/__init__.py": "",
        "app/settings.py": f'API_TOKEN = "{FAKE_SECRET}"\n',
        "tests/test_app.py": TEST_FILE.format(counter=json.dumps(str(counter))),
        "tools/fake_scan.py": FAKE_SCANNER,
    }
    make_repo(project, files)
    (project / ".env").write_text(f"PASSWORD={ENV_SECRET}\n", encoding="utf-8")


def _files_with(folder: Path, text: str) -> list[str]:
    needle = text.encode("utf-8")
    # as_posix(): "out/..." also on Windows, where str() would give "out\...".
    files = [p for p in folder.rglob("*") if p.is_file() and needle in p.read_bytes()]
    return sorted(p.relative_to(folder).as_posix() for p in files)


def test_two_runs_on_a_real_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QA_HOME", str(tmp_path / "qa-home"))
    paths = default_paths()
    project = tmp_path / "project"
    counter = tmp_path / "counter"
    _make_project(project, counter)
    assert git(project, "status", "--porcelain") == "?? .env\n"

    # ---- run 1: everything is new
    first = run_pipeline(project, paths)

    assert (first.status, first.exit_code, first.run_id) == (RunStatus.FINISHED, 1, 1)
    assert first.counts is not None
    counts = first.counts
    assert (counts.tests_total, counts.tests_passed, counts.tests_failed, counts.tests_flaky) == (3, 1, 1, 1)
    assert (counts.findings_new, counts.findings_known) == (4, 0)
    assert counts.lines_valid > 0  # coverage was measured

    with Store.open(paths.store) as store:
        findings = {f.kind: f for f in store.findings_for_run(1)}
        outcomes = {r.test_id: r.outcome for r in store.test_results_for_run(1)}
        failed_message = [r.message for r in store.test_results_for_run(1) if r.outcome is TestOutcome.FAILED][0]
    assert set(findings) == {FindingKind.TEST_FAILURE, FindingKind.FLAKY_TEST, FindingKind.SAST, FindingKind.SECRET}
    assert findings[FindingKind.TEST_FAILURE].rule_id == "tests/test_app.py::test_always_fails"
    assert findings[FindingKind.TEST_FAILURE].proof_level is ProofLevel.REPRODUCED
    assert findings[FindingKind.FLAKY_TEST].rule_id == "tests/test_app.py::test_fails_only_the_first_time"
    assert findings[FindingKind.FLAKY_TEST].proof_level is ProofLevel.TOOL_REPORTED
    assert outcomes["tests/test_app.py::test_fails_only_the_first_time"] is TestOutcome.FLAKY
    assert outcomes["tests/test_app.py::test_runs_in_a_clean_copy"] is TestOutcome.PASSED
    secret = findings[FindingKind.SECRET]
    assert (secret.path, secret.line, secret.snippet) == ("app/settings.py", 1, None)
    assert findings[FindingKind.SAST].snippet == f'API_TOKEN = "{MASK_TEXT}"'
    # pytest shortened the token in the failure text to "start...end". Both parts are masked.
    assert failed_message == f"assert '{MASK_TEXT}...{MASK_TEXT}' == 'expected'"

    # ---- run 2: the same commit, through the command line
    counter.unlink()  # the flaky test fails once again, so run 2 sees the same things
    second = CliRunner().invoke(app, ["run", "--project", str(project)])

    assert second.exit_code == 0, second.output
    assert "Run 2: e2e-demo" in second.output
    assert "Findings: 0 new, 4 known, 0 resolved" in second.output

    # ---- no secret in the store, the reports or the audit log
    dump = dump_store(paths.store)
    assert "run.finish" in dump  # the dump really holds the audit log
    assert FAKE_SECRET not in dump
    assert FAKE_SECRET[:8] not in dump and FAKE_SECRET[-8:] not in dump  # no part of it either
    with Store.open(paths.store) as store:
        audit = json.dumps([entry.model_dump() for entry in store.audit_entries(1000)])
    assert FAKE_SECRET not in audit
    assert "stdout" not in audit and "stderr" not in audit
    in_home = _files_with(paths.home, FAKE_SECRET)
    # Only raw tool output may hold the token. The raw file of the secret scanner is deleted.
    assert all(name.startswith("out/") for name in in_home), in_home
    assert not list(paths.out.rglob("betterleaks.sarif"))
    assert len(list(paths.reports.iterdir())) == 6  # run-1, run-2 and latest, as .md and .html

    # ---- the untracked .env never left the project folder
    assert _files_with(paths.home, ENV_SECRET) == []
    assert ENV_SECRET not in dump

    # ---- the report is honest about the sandbox
    markdown = (paths.reports / "run-2.md").read_text(encoding="utf-8")
    assert "sandbox: none" in markdown
    assert "not isolated" in markdown
    assert "sandbox self-checks" in markdown

    # ---- nothing was written into the project, and the clean copies are gone
    assert git(project, "status", "--porcelain") == "?? .env\n"
    assert list(paths.work.iterdir()) == []
