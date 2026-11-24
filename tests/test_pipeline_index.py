"""Tests for the code index stage of the pipeline (fake adapter, real checkout and index)."""

from __future__ import annotations

from pathlib import Path

import pytest

import qa.pipeline as pipeline
from qa.adapters.base import TestRunOutput
from qa.index import CodeIndexError, find_symbols, index_file, read_info, search
from qa.models import RunStatus, TestOutcome, TestsConfig
from qa.paths import QaPaths
from qa.pipeline import INDEX_AREA, PipelineResult, run_pipeline
from qa.redact import MASK_TEXT
from qa.runner import CommandRunner
from qa.scanners import ScanOutput
from qa.store import Store
from tests.test_checkout import git, make_repo
from tests.test_pipeline import FakeAdapter, _parts, _result

SECRET = "tok_live_9f8e7d6c5b4a3210"
QA_TOML = '[project]\nname = "demo"\n[tests]\nrerun_failed = 0\n[scanners]\nenabled = []\n[sandbox]\nbackend = "none"\n'
FILES = {
    "qa.toml": QA_TOML,
    "app/settings.py": f'API_TOKEN = "{SECRET}"\n',
    "app/calc.py": "def add(a, b):\n    return a + b\n",
}
SECRET_FOUND = [ScanOutput(scanner="betterleaks", secret_strings=[SECRET])]


@pytest.fixture
def paths(tmp_path: Path) -> QaPaths:
    return QaPaths(home=tmp_path / "home")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    make_repo(folder, FILES)
    return folder


def _index_path(paths: QaPaths) -> Path:
    return index_file(paths.index.resolve(), "demo")


def _raw(path: Path) -> bytes:
    return b"".join(file.read_bytes() for file in sorted(path.parent.glob(path.name + "*")))


def _run(project: Path, paths: QaPaths, outputs: list[ScanOutput] | None = None, adapter: FakeAdapter | None = None) -> PipelineResult:
    adapter = adapter or FakeAdapter(results=[_result("t_ok", TestOutcome.PASSED)])
    result = run_pipeline(project, paths, parts=_parts(adapter, outputs or []))
    assert result.status is RunStatus.FINISHED, result.message
    return result


def _index_audit(paths: QaPaths) -> list[dict]:
    with Store.open(paths.store) as store:
        return [entry.detail for entry in store.audit_entries(500) if entry.action == "run.index"]


def test_a_run_makes_the_index_for_its_commit(project: Path, paths: QaPaths) -> None:
    result = _run(project, paths)
    info = read_info(_index_path(paths))
    assert info is not None
    assert info.commit_sha == git(project, "rev-parse", "HEAD").strip()
    assert (info.project, info.files) == ("demo", 3)
    assert find_symbols(_index_path(paths), "add")[0].path == "app/calc.py"
    audit = _index_audit(paths)
    assert len(audit) == 1
    assert audit[0]["run_id"] == result.run_id and audit[0]["updated"] is True
    assert (audit[0]["files_read"], audit[0]["files_kept"], audit[0]["files"]) == (3, 0, 3)


def test_the_second_run_reads_only_the_changed_file(project: Path, paths: QaPaths) -> None:
    _run(project, paths)
    (project / "app" / "calc.py").write_text("def add(a, b):\n    return b + a\n", encoding="utf-8")
    git(project, "commit", "-q", "-am", "second")
    _run(project, paths)
    second = _index_audit(paths)[1]
    assert (second["files_read"], second["files_kept"], second["files_removed"]) == (1, 2, 0)
    info = read_info(_index_path(paths))
    assert info is not None and info.commit_sha == git(project, "rev-parse", "HEAD").strip()


class WritingAdapter(FakeAdapter):
    """A test suite that writes a file into the clean copy."""

    def run_tests(self, project_dir: Path, runner: CommandRunner, out_dir: Path, config: TestsConfig) -> TestRunOutput:
        (project_dir / "made_by_a_test.py").write_text("def written_by_a_test():\n    pass\n", encoding="utf-8")
        return super().run_tests(project_dir, runner, out_dir, config)


def test_a_file_that_a_test_writes_is_not_indexed(project: Path, paths: QaPaths) -> None:
    adapter = WritingAdapter(results=[_result("t_ok", TestOutcome.PASSED)])
    _run(project, paths, adapter=adapter)
    assert adapter.seen_files is not None  # the tests did run
    info = read_info(_index_path(paths))
    assert info is not None and info.files == 3
    assert find_symbols(_index_path(paths), "written_by_a_test") == []


def test_a_known_secret_never_reaches_the_index_file(project: Path, paths: QaPaths) -> None:
    _run(project, paths, SECRET_FOUND)
    assert SECRET.encode() not in _raw(_index_path(paths))
    assert any(MASK_TEXT in hit.text for hit in search(_index_path(paths), "API_TOKEN"))


def test_a_secret_found_in_a_later_run_is_removed_from_the_index_file(project: Path, paths: QaPaths) -> None:
    _run(project, paths)  # no secret scanner in this run
    assert SECRET.encode() in _raw(_index_path(paths))  # so the token is in the index: this test can fail
    _run(project, paths, SECRET_FOUND)
    assert SECRET.encode() not in _raw(_index_path(paths))
    assert _index_audit(paths)[1]["files_read"] == 0  # no file changed: the stored text was masked


@pytest.mark.parametrize("error", [CodeIndexError("The code index file cannot be written."), RuntimeError("bug")])
def test_an_index_error_does_not_end_the_run(
    project: Path, paths: QaPaths, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(pipeline, "update_index", broken)
    result = _run(project, paths)
    assert result.exit_code == 0 and result.counts is not None and result.counts.tests_passed == 1
    name = type(error).__name__
    with Store.open(paths.store) as store:
        notes = {item.area: item.reason for item in store.not_tested_for_run(result.run_id or 0)}
    assert notes[INDEX_AREA] == f'The code index could not be updated ({name}). "qa ask code" does not work for this run.'
    assert _index_audit(paths) == [{"run_id": result.run_id, "updated": False, "error": name}]
    assert read_info(_index_path(paths)) is None
