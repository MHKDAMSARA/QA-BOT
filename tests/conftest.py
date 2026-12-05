"""Settings that pytest applies to every test file in this folder."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.fake_ollama import FakeOllama

# Windows error "A required privilege is not held by the client".
_WINDOWS_NO_PRIVILEGE = 1314


@pytest.fixture(autouse=True)
def _own_qa_home(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Every test gets an empty folder of the hub, so nothing of this machine (adb, the virtual phone,
    the store) is used by chance. QA_REAL_HOME=1 keeps the real one, for the tests on a real phone."""
    if os.environ.get("QA_REAL_HOME") != "1":
        monkeypatch.setenv("QA_HOME", str(tmp_path_factory.mktemp("qa-home")))


@pytest.fixture
def ollama() -> Iterator[FakeOllama]:
    """A stand-in for the model server, on 127.0.0.1. No real model is used in the tests."""
    server = FakeOllama().start()
    yield server
    server.stop()


@pytest.fixture(autouse=True)
def _skip_when_symlinks_are_not_allowed(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Skip, not fail, a test that needs a symbolic link on a Windows
    account that may not create one.

    Windows allows symbolic links only in developer mode or for an
    administrator. Some tests need a link to check that the tool does not
    follow it. On Linux and macOS nothing is changed here.

    pytest's own "...current" link to its newest temp folder keeps the plain
    error: pytest goes on without that link. A skip there would skip every
    test that asks for tmp_path.
    """
    if os.name == "nt":
        real_symlink_to = Path.symlink_to
        base = tmp_path_factory.getbasetemp()

        def symlink_to(self: Path, target: str | Path, target_is_directory: bool = False) -> None:
            try:
                real_symlink_to(self, target, target_is_directory)
            except OSError as error:
                pytests_own = self.name.endswith("current") and self.parent in (base, base.parent)
                if getattr(error, "winerror", None) == _WINDOWS_NO_PRIVILEGE and not pytests_own:
                    pytest.skip("this Windows account cannot create symbolic links")
                raise

        monkeypatch.setattr(Path, "symlink_to", symlink_to)
    yield
