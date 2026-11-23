from __future__ import annotations

import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from qa.models import SandboxLevel
from qa.runner import EXIT_NOT_FOUND, EXIT_TIMEOUT, CommandResult
from qa.selfcheck import CHECK_HOST_SECRET, CHECK_NO_NETWORK, SelfCheckResult, run_self_checks
from tests.helpers import LocalRunner

GOOD_NET = "QA_NET_DONE\n"


class FakeSandbox:
    """A fake runner. ``leaks`` = it can read host files (a broken sandbox)."""

    level = SandboxLevel.BASIC

    def __init__(self, net_stdout: str = GOOD_NET, *, leaks: bool = False, cat_exit: int = 1) -> None:
        self.net_stdout = net_stdout
        self.leaks = leaks
        self.cat_exit = cat_exit
        self.calls: list[tuple[list[str], Path]] = []
        self.secret_path: Path | None = None

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        writable_dirs: Sequence[Path] = (),
        readonly_dirs: Sequence[Path] = (),
        timeout_s: int = 600,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        args = list(argv)
        self.calls.append((args, cwd))
        if args[0] == "sh":
            return CommandResult(argv=args, exit_code=0, stdout=self.net_stdout)
        self.secret_path = Path(args[1])
        assert self.secret_path.is_file()  # the secret exists during the check
        if self.leaks:
            return CommandResult(argv=args, exit_code=0, stdout=self.secret_path.read_text())
        timed_out = self.cat_exit == EXIT_TIMEOUT
        return CommandResult(argv=args, exit_code=self.cat_exit, stderr="No such file", timed_out=timed_out)

    def describe(self) -> str:
        return "sandbox: fake"


@pytest.fixture
def scratch(tmp_path: Path) -> Path:
    d = tmp_path / "scratch"
    d.mkdir()
    return d


def _by_name(results: list[SelfCheckResult]) -> dict[str, SelfCheckResult]:
    return {r.name: r for r in results}


def test_good_sandbox_passes_both_checks(scratch: Path) -> None:
    runner = FakeSandbox()
    results = run_self_checks(runner, scratch)
    assert [r.name for r in results] == [CHECK_NO_NETWORK, CHECK_HOST_SECRET]
    assert all(r.passed and r.applicable for r in results)
    assert runner.calls[0][0][:2] == ["sh", "-c"]
    assert runner.calls[1][0][0] == "cat"
    assert all(cwd == scratch for _, cwd in runner.calls)


def test_secret_file_is_outside_scratch_and_deleted(scratch: Path) -> None:
    runner = FakeSandbox()
    run_self_checks(runner, scratch)
    assert runner.secret_path is not None
    assert scratch not in runner.secret_path.parents
    assert scratch.parent in runner.secret_path.parents
    assert not runner.secret_path.exists()
    assert list(scratch.parent.iterdir()) == [scratch]


def test_readable_host_secret_fails_and_token_is_not_shown(scratch: Path) -> None:
    runner = FakeSandbox(leaks=True)
    result = _by_name(run_self_checks(runner, scratch))[CHECK_HOST_SECRET]
    assert not result.passed and result.applicable
    assert result.detail == "the sandbox could read a file of the host"
    assert list(scratch.parent.iterdir()) == [scratch]


@pytest.mark.parametrize(
    "stdout",
    [
        "QA_NET_IFACE eth0\nQA_NET_DONE\n",  # an interface other than lo
        "QA_NET_CONNECTED\nQA_NET_DONE\n",  # a connection worked
        "",  # the script did not reach its end
    ],
)
def test_network_check_fails(stdout: str, scratch: Path) -> None:
    result = _by_name(run_self_checks(FakeSandbox(stdout), scratch))[CHECK_NO_NETWORK]
    assert not result.passed and result.applicable


def test_network_check_without_probe_tool_says_so(scratch: Path) -> None:
    result = _by_name(run_self_checks(FakeSandbox("QA_NET_NO_PROBE\nQA_NET_DONE\n"), scratch))[CHECK_NO_NETWORK]
    assert result.passed
    assert "no tool" in result.detail


@pytest.mark.parametrize("exit_code", [EXIT_NOT_FOUND, EXIT_TIMEOUT])
def test_check_that_could_not_run_fails(exit_code: int, scratch: Path) -> None:
    result = _by_name(run_self_checks(FakeSandbox(cat_exit=exit_code), scratch))[CHECK_HOST_SECRET]
    assert not result.passed


def test_level_none_is_not_applicable_and_runs_nothing(scratch: Path) -> None:
    runner = LocalRunner()
    results = run_self_checks(runner, scratch)
    assert [r.name for r in results] == [CHECK_NO_NETWORK, CHECK_HOST_SECRET]
    for r in results:
        assert not r.passed and not r.applicable
        assert r.detail == "not applicable: commands run on the host"
    assert runner.calls == []


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")
def test_real_script_and_cat_on_the_host_are_judged(scratch: Path) -> None:
    """Run the real sh script and the real cat on this machine, labelled as
    a sandbox. The host can read its own file, so that check must fail. The
    network check must give a clear answer (the script has no syntax error)."""

    class HostAsSandbox(LocalRunner):
        level = SandboxLevel.BASIC

    runner = HostAsSandbox()
    results = _by_name(run_self_checks(runner, scratch))
    assert not results[CHECK_HOST_SECRET].passed
    assert results[CHECK_NO_NETWORK].detail != "the check did not run to the end"
    assert results[CHECK_NO_NETWORK].detail != "the check did not finish in time"
