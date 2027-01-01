from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.fake_ollama import FakeOllama

_WINDOWS_NO_PRIVILEGE = 1314


@pytest.fixture(autouse=True)
def _own_qa_home(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    if os.environ.get('QA_REAL_HOME') != '1':
        monkeypatch.setenv('QA_HOME', str(tmp_path_factory.mktemp('qa-home')))


@pytest.fixture
def ollama() -> Iterator[FakeOllama]:
    server = FakeOllama().start()
    yield server
    server.stop()


@pytest.fixture(autouse=True)
def _skip_when_symlinks_are_not_allowed(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    if os.name == 'nt':
        real_symlink_to = Path.symlink_to
        base = tmp_path_factory.getbasetemp()

        def symlink_to(self: Path, target: str | Path, target_is_directory: bool = False) -> None:
            try:
                real_symlink_to(self, target, target_is_directory)
            except OSError as error:
                pytests_own = self.name.endswith('current') and self.parent in (base, base.parent)
                if getattr(error, 'winerror', None) == _WINDOWS_NO_PRIVILEGE and not pytests_own:
                    pytest.skip('this Windows account cannot create symbolic links')
                raise

        monkeypatch.setattr(Path, 'symlink_to', symlink_to)
    yield
