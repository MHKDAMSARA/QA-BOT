"""The API tests as a stage of "qa run", on a real project: a small app with a
bug that was put in on purpose (PLAN.md, section 7, Phase 3, "Done when", point 6).

The project has a tiny HTTP app. The pipeline starts it from the clean copy
of the commit, sends the requests, replays the failure and stops the app.
"""

from __future__ import annotations

import json
import socket
import sys
from contextlib import closing
from pathlib import Path

import pytest

from qa.models import FindingKind, ProofLevel, RunReport, RunStatus
from qa.paths import QaPaths
from qa.pipeline import run_pipeline
from qa.scope import scope_file
from qa.store import Store
from tests.test_checkout import git, make_repo

SERVER = '''\
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BUG = (Path(__file__).parent / "bug.txt").exists()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"ok": True})
        elif self.path == "/baskets/1":
            if BUG:
                self._send(500, {"error": "division by zero"})
            else:
                self._send(200, {"id": 1, "items": [], "total": 0})
        else:
            self._send(404, {"error": "not found"})


print("the demo app starts", flush=True)
ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
'''
CONTRACT = {
    "openapi": "3.0.3",
    "info": {"title": "API demo", "version": "1"},
    "paths": {
        "/health": {"get": {"responses": {"200": {"description": "ok"}}}},
        "/baskets/{id}": {
            "get": {
                "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}, "example": 1}],
                "responses": {
                    "200": {
                        "description": "a basket",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["id", "items", "total"],
                                    "properties": {"total": {"type": "number", "minimum": 0}},
                                }
                            }
                        },
                    }
                },
            }
        },
    },
}
EXAMPLES = '[[example]]\nname = "an empty basket costs nothing"\npath = "/baskets/1"\nexpect_status = 200\nexpect_json = { total = 0 }\n'
QA_TOML = """\
[project]
name = "api-demo"
[tests]
command = [{python}, "-m", "pytest", "-q"]
rerun_failed = 0
[scanners]
enabled = []
[sandbox]
backend = "none"
[api]
enabled = {enabled}
contract = "openapi.json"
examples = "api-examples.toml"
start = [{python}, {script}, "{port}"]
start_timeout_s = {timeout}
request_timeout_s = 5.0
"""


def _free_port() -> int:
    with closing(socket.socket()) as free:
        free.bind(("127.0.0.1", 0))
        return int(free.getsockname()[1])


def _listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0):
            return True
    except OSError:
        return False


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.port = _free_port()
        self.project = tmp_path / "project"
        self.paths = QaPaths(home=(tmp_path / "qa-home").resolve()).ensure()
        make_repo(
            self.project,
            {
                "qa.toml": self.config(),
                "app/server.py": SERVER,
                "app/bug.txt": "the bug that was put in on purpose\n",
                "openapi.json": json.dumps(CONTRACT),
                "api-examples.toml": EXAMPLES,
                "tests/test_ok.py": "def test_ok():\n    assert True\n",
            },
        )
        self.scope = scope_file(self.paths.scopes, "api-demo")
        self.write_scope()

    def config(self, enabled: bool = True, script: str = "app/server.py", timeout: int = 30) -> str:
        python = json.dumps(sys.executable)
        return QA_TOML.format(
            python=python, enabled=str(enabled).lower(), script=json.dumps(script), port=self.port, timeout=timeout
        )

    def write_config(self, **changes: object) -> None:
        (self.project / "qa.toml").write_text(self.config(**changes), encoding="utf-8")  # type: ignore[arg-type]

    def write_scope(self) -> None:
        self.scope.write_text(
            f'environment = "test"\n[[target]]\nbase_url = "http://127.0.0.1:{self.port}"\n'
            "[limits]\nrequests_per_second = 50\n",
            encoding="utf-8",
        )

    def run(self) -> tuple[int, RunReport]:
        result = run_pipeline(self.project, self.paths)
        assert result.status is RunStatus.FINISHED, result.message
        assert result.run_id is not None
        with Store.open(self.paths.store) as store:
            return result.exit_code, store.build_report(result.run_id)

    def audit(self, action: str) -> dict[str, object]:
        with Store.open(self.paths.store) as store:
            return [entry.detail for entry in store.audit_entries() if entry.action == action][-1]


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def _api(findings: list) -> list:  # type: ignore[type-arg]
    return [finding for finding in findings if finding.kind is FindingKind.API]


def _reasons(report: RunReport, area: str = "api tests") -> list[str]:
    return [item.reason for item in report.not_tested if item.area == area]


def test_a_bug_put_in_on_purpose_is_found_replayed_and_reported(world: World) -> None:
    # Run 1: the app answers /baskets/1 with a server error.
    code, report = world.run()
    assert code == 1  # new findings
    api_findings = _api(report.new_findings)
    assert len(api_findings) == 2  # once from your example, once from the contract
    for finding in api_findings:
        assert (finding.path, finding.rule_id) == ("GET /baskets/{id}", "api.server-error")
        assert finding.proof_level is ProofLevel.REPRODUCED
        assert "It failed again in 3 of 3 replays." in finding.message
        assert finding.snippet is not None and "division by zero" in finding.snippet
    assert any('the example "an empty basket costs nothing"' in finding.message for finding in api_findings)
    assert report.counts.by_kind.get("api") == 2
    # The report shows the finding with its evidence, and says how the scope was kept.
    markdown = (world.paths.reports / "latest.md").read_text(encoding="utf-8")
    assert "### API findings" in markdown and "Evidence: `GET /baskets/1 | answer: status 500 after " in markdown
    assert "division by zero" in markdown and "- Bug (reproduced), severity high: `api.server-error`" in markdown
    assert _reasons(report, "api scope") == [
        "The requests were kept inside the scope file by the tool itself. A network wall around the test system is not built yet."
    ]
    assert _reasons(report) == []
    # 3 planned requests: the example, GET /health, GET /baskets/{id}. Two fail and are sent 3 more times each.
    assert world.audit("run.api") == {
        "run_id": 1, "cases": 3, "sent": 3, "failed": 2, "reproduced": 2, "requests": 9, "incomplete": False,
    }  # fmt: skip
    # The test copy was stopped, and its output was kept with the run.
    assert not _listening(world.port)
    (log,) = world.paths.out.glob("*/api-app.log")
    assert "the demo app starts" in log.read_text(encoding="utf-8")

    # Run 2, the same commit: nothing is new.
    code, report = world.run()
    assert code == 0 and _api(report.new_findings) == [] and len(_api(report.known_findings)) == 2

    # Run 3: the bug is fixed in a new commit. The findings are gone.
    git(world.project, "rm", "-q", "app/bug.txt")
    git(world.project, "commit", "-q", "-m", "fix the basket")
    code, report = world.run()
    assert code == 0 and _api(report.new_findings) == [] and _api(report.known_findings) == []
    assert len(_api(report.resolved_findings)) == 2
    assert not _listening(world.port)


def test_when_the_api_tests_cannot_run_older_findings_stay_known(world: World) -> None:
    code, report = world.run()
    assert code == 1 and len(_api(report.new_findings)) == 2

    # The start command is broken: the app ends at once.
    world.write_config(script="app/no-such-file.py")
    code, report = world.run()
    assert code == 0 and len(_api(report.known_findings)) == 2 and _api(report.resolved_findings) == []
    (reason,) = _reasons(report)
    assert reason.startswith("The test copy of the app ended by itself, with exit code ")
    assert reason.endswith("Its output is in the file api-app.log of this run.")
    assert world.audit("run.api")["incomplete"] is True

    # The scope file is gone: nothing is sent, and the app is not even started.
    world.write_config()
    world.scope.unlink()
    before = len(list(world.paths.out.glob("*/api-app.log")))
    code, report = world.run()
    assert code == 0 and len(_api(report.known_findings)) == 2
    assert "There is no scope file" in _reasons(report)[0] and 'Use "qa scope init"' in _reasons(report)[0]
    assert len(list(world.paths.out.glob("*/api-app.log"))) == before

    # The scope file names another port: the app starts, but the tool only looks at the port of the scope file.
    world.write_config(timeout=2)
    world.scope.write_text('environment = "test"\n[[target]]\nbase_url = "http://127.0.0.1:9"\n', encoding="utf-8")
    code, report = world.run()
    assert code == 0 and len(_api(report.known_findings)) == 2
    assert _reasons(report)[0].startswith("The test copy of the app did not accept connections in 2 seconds.")
    assert not _listening(world.port)  # the app was stopped again


def test_api_tests_that_are_turned_off_keep_their_older_findings(world: World) -> None:
    code, report = world.run()
    assert len(_api(report.new_findings)) == 2
    world.write_config(enabled=False)
    code, report = world.run()
    assert code == 0 and len(_api(report.known_findings)) == 2 and _api(report.resolved_findings) == []
    assert _reasons(report) == ["The API tests are off in qa.toml. Their older findings are kept as known."]

    # A project that never had API tests gets no line about them.
    with Store.open(world.paths.store) as store:
        actions = [entry.action for entry in store.audit_entries()]
    assert actions.count("run.api") == 1
