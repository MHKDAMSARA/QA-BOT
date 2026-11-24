"""The mutation step in a real run: a tiny project whose tests miss the edges.

PLAN.md, section 7, Phase 5: "Store the mutants that your old tests miss.
This list is already a useful weak tests report."
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from qa.models import FindingKind, ProofLevel, RunReport, RunStatus
from qa.mutation import is_test_file
from qa.paths import QaPaths
from qa.pipeline import run_pipeline
from qa.store import Store
from tests.test_checkout import git, make_repo

CALC = '''\
"""Prices."""


def shipping(weight):
    if weight > 20:
        return 15
    return 5


def is_cheap(price):
    return price < 10
'''
WEAK_TESTS = '''\
from app.calc import is_cheap, shipping


def test_shipping():
    assert shipping(5) == 5
    assert shipping(30) == 15


def test_cheap():
    assert is_cheap(5)
    assert not is_cheap(50)
'''
BETTER_TESTS = WEAK_TESTS.replace(
    "    assert shipping(30) == 15\n",
    "    assert shipping(30) == 15\n    assert shipping(20) == 5\n    assert shipping(21) == 15\n",
)
QA_TOML = """\
[project]
name = "mutation-demo"
[tests]
command = [{python}, "-m", "pytest"]
rerun_failed = 0
[scanners]
enabled = []
[sandbox]
backend = "none"
[mutation]
enabled = true
{more}
"""


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.project = tmp_path / "project"
        self.paths = QaPaths(home=(tmp_path / "qa-home").resolve()).ensure()
        make_repo(
            self.project,
            {
                "qa.toml": self.config(),
                "app/__init__.py": "",
                "app/calc.py": CALC,
                "tests/test_calc.py": WEAK_TESTS,
            },
        )

    def config(self, more: str = "") -> str:
        return QA_TOML.format(python=json.dumps(sys.executable), more=more)

    def write_config(self, more: str) -> None:
        (self.project / "qa.toml").write_text(self.config(more), encoding="utf-8")

    def run(self, trigger: str = "nightly") -> tuple[int, RunReport]:
        result = run_pipeline(self.project, self.paths, trigger=trigger)
        assert result.status is RunStatus.FINISHED, result.message
        assert result.run_id is not None
        with Store.open(self.paths.store) as store:
            return result.exit_code, store.build_report(result.run_id)

    def audit(self, action: str) -> list[dict[str, object]]:
        with Store.open(self.paths.store) as store:
            return [entry.detail for entry in store.audit_entries() if entry.action == action]


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def _gaps(findings: list) -> list[tuple[str, int | None]]:  # type: ignore[type-arg]
    return sorted((finding.rule_id, finding.line) for finding in findings if finding.kind is FindingKind.MUTANT)


def _notes(report: RunReport) -> list[str]:
    return [item.reason for item in report.not_tested if item.area == "mutation step"]


def test_the_step_finds_the_edges_that_no_test_checks(world: World) -> None:
    # Run 1, started by the nightly timer: four changes survive all tests.
    code, report = world.run()
    assert code == 1
    assert _gaps(report.new_findings) == [
        ("mutant.compare", 5),  # "weight > 20" can be "weight >= 20"
        ("mutant.compare", 11),  # "price < 10" can be "price <= 10"
        ("mutant.number", 5),  # 20 can be 21
        ("mutant.number", 11),  # 10 can be 11
    ]
    for finding in report.new_findings:
        assert finding.proof_level is ProofLevel.REPRODUCED and finding.tool == "mutation" and finding.path == "app/calc.py"
    by_line = {(f.rule_id, f.line): f for f in report.new_findings}
    edge = by_line[("mutant.compare", 5)]
    assert edge.message == "All tests still pass when `>` became `>=` in the function shipping. So no test checks this."
    assert edge.snippet == "if weight > 20:"
    assert world.audit("run.mutation") == [
        {"run_id": 1, "possible": 9, "tried": 9, "killed": 5, "survived": 4, "timeout": 0, "error": 0}
    ]
    assert _notes(report) == []
    markdown = (world.paths.reports / "latest.md").read_text(encoding="utf-8")
    assert "### Gaps in the tests" in markdown and "- Gap in the tests (reproduced), severity low: `mutant.compare`" in markdown
    assert "Code: `if weight > 20:`" in markdown and "Bug" not in markdown  # a gap in the tests is never called a bug
    # Nothing was written into your project, and no changed file is left anywhere.
    assert git(world.project, "status", "--porcelain").strip() == ""
    assert (world.project / "app" / "calc.py").read_text(encoding="utf-8") == CALC
    assert list(world.paths.work.iterdir()) == []

    # Run 2, started by hand: the step does not run (it is slow), and the gaps stay known.
    code, report = world.run(trigger="manual")
    assert code == 0 and len(_gaps(report.known_findings)) == 4 and _gaps(report.resolved_findings) == []
    assert len(world.audit("run.mutation")) == 1 and _notes(report) == []

    # Run 3: better tests for shipping are committed. Its two gaps are closed. The others stay.
    (world.project / "tests" / "test_calc.py").write_text(BETTER_TESTS, encoding="utf-8")
    git(world.project, "commit", "-q", "-am", "test the edge of shipping")
    code, report = world.run()
    assert code == 0 and _gaps(report.new_findings) == []
    assert _gaps(report.known_findings) == [("mutant.compare", 11), ("mutant.number", 11)]
    assert _gaps(report.resolved_findings) == [("mutant.compare", 5), ("mutant.number", 5)]
    assert world.audit("run.mutation")[-1]["survived"] == 2


def test_the_step_keeps_its_limits_and_tries_known_gaps_first(world: World) -> None:
    world.run()
    world.write_config("max_mutants = 4")
    code, report = world.run()
    # The four known gaps are tried first, so none of them is lost to the limit.
    assert code == 0 and len(_gaps(report.known_findings)) == 4
    assert world.audit("run.mutation")[-1] == {
        "run_id": 2, "possible": 9, "tried": 4, "killed": 0, "survived": 4, "timeout": 0, "error": 0,
    }  # fmt: skip
    assert _notes(report) == ["4 of 9 possible changes were tried in this run. The others wait for another run."]

    # With a limit of 2 only two are tried. The two that were not tried stay known too.
    world.write_config("max_mutants = 2")
    code, report = world.run()
    assert code == 0 and len(_gaps(report.known_findings)) == 4 and _gaps(report.resolved_findings) == []

    # Only files under a path that qa.toml names.
    world.write_config('paths = ["lib/"]')
    code, report = world.run()
    assert world.audit("run.mutation")[-1]["possible"] == 0
    assert _gaps(report.resolved_findings) != []  # no change is possible there any more


def test_with_failing_tests_the_step_does_not_run(world: World) -> None:
    world.run()
    (world.project / "tests" / "test_calc.py").write_text(WEAK_TESTS + "\n\ndef test_broken():\n    assert False\n", encoding="utf-8")
    git(world.project, "commit", "-q", "-am", "a failing test")
    _code, report = world.run()
    assert _notes(report) == ["The tests are not all green. The mutation step only makes sense when they are."]
    assert len(_gaps(report.known_findings)) == 4  # the older gaps are not "fixed" by this
    assert world.audit("run.mutation")[-1]["tried"] == 0


def test_test_files_are_never_changed() -> None:
    for path in ("tests/test_calc.py", "app/tests/x.py", "app/test_x.py", "app/x_test.py", "conftest.py", "app/conftest.py"):
        assert is_test_file(path), path
    for path in ("app/calc.py", "app/contest.py", "app/latest.py", "testing.py"):
        assert not is_test_file(path), path
