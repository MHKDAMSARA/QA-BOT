from __future__ import annotations

import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

import qa.sandbox as sandbox
from qa.models import SandboxConfig, SandboxLevel
from qa.runner import EXIT_NOT_FOUND, EXIT_TIMEOUT, CommandRunner, RunnerError
from qa.sandbox import HostRunner, PodmanRunner, ProcessOutput, make_runner

PY = sys.executable


# ---------- HostRunner (real processes) ----------


def test_host_success_and_describe(tmp_path: Path) -> None:
    runner = HostRunner()
    result = runner.run([PY, "-c", "import os; print(os.getcwd())"], cwd=tmp_path)
    assert result.exit_code == 0
    assert result.stdout.strip() == str(tmp_path.resolve())
    assert not result.timed_out
    assert runner.level is SandboxLevel.NONE
    assert runner.describe() == "sandbox: none (commands run on this machine, not isolated)"
    assert isinstance(runner, CommandRunner)


def test_host_non_zero_exit(tmp_path: Path) -> None:
    result = HostRunner().run([PY, "-c", "import sys; sys.stderr.write('bad'); sys.exit(3)"], cwd=tmp_path)
    assert result.exit_code == 3
    assert result.stderr == "bad"


def test_host_missing_program(tmp_path: Path) -> None:
    result = HostRunner().run(["qa-no-such-program-xyz"], cwd=tmp_path)
    assert result.exit_code == EXIT_NOT_FOUND
    assert not result.timed_out


def test_host_missing_cwd_is_runner_error(tmp_path: Path) -> None:
    with pytest.raises(RunnerError):
        HostRunner().run([PY, "-c", "pass"], cwd=tmp_path / "missing")


def _start_counting_child(counter: Path, then: str) -> str:
    """Code of a program that starts a child, waits until the child runs,
    and then does ``then``. The child writes a rising number into
    ``counter`` ten times a second, for one minute."""
    child = (
        "import pathlib, time\n"
        f"p = pathlib.Path({str(counter)!r})\n"
        "for i in range(600):\n"
        "    p.write_text(str(i))\n"
        "    time.sleep(0.1)\n"
    )
    return (
        "import pathlib, subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}])\n"
        f"while not pathlib.Path({str(counter)!r}).exists():\n"
        "    time.sleep(0.05)\n"
        f"{then}\n"
    )


def _still_counting(counter: Path) -> bool:
    before = counter.read_text()
    time.sleep(0.6)
    return counter.read_text() != before


def test_host_timeout_kills_child_process(tmp_path: Path) -> None:
    counter = tmp_path / "counter.txt"
    code = _start_counting_child(counter, then="time.sleep(60)")
    start = time.monotonic()
    result = HostRunner().run([PY, "-c", code], cwd=tmp_path, timeout_s=3)
    assert time.monotonic() - start < 20
    assert result.exit_code == EXIT_TIMEOUT
    assert result.timed_out
    assert counter.exists()  # the child did run
    assert not _still_counting(counter)  # and it was stopped with its parent


STORE_PYTHON = os.name == "nt" and "WindowsApps" in sys.base_prefix


@pytest.mark.skipif(
    STORE_PYTHON,
    reason="Windows lets a Microsoft Store Python leave its job, so a child that is left behind is not found",
)
def test_host_stops_a_child_that_is_left_behind(tmp_path: Path) -> None:
    counter = tmp_path / "counter.txt"
    code = _start_counting_child(counter, then="sys.exit(0)")
    result = HostRunner().run([PY, "-c", code], cwd=tmp_path, timeout_s=30)
    assert result.exit_code == 0 and not result.timed_out
    assert counter.exists()
    assert not _still_counting(counter)


def test_host_takes_a_program_name_from_path(tmp_path: Path) -> None:
    # Only the folder of this Python is on PATH. The name "python" must
    # give this Python, also on Windows, which would look elsewhere first.
    folder = Path(PY).parent
    code = "import sys; print(sys.executable)"
    result = HostRunner().run(["python", "-c", code], cwd=tmp_path, env={"PATH": str(folder)})
    assert result.exit_code == 0, result.stderr
    assert result.argv[0] == "python"  # the result shows the command as it was given
    assert Path(result.stdout.strip()).parent.samefile(folder)


def test_windows_program_search_uses_path_folders_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    cwd = tmp_path / "cwd"
    for folder in (bin_dir, cwd):
        folder.mkdir()
    (bin_dir / "tool.exe").write_bytes(b"")
    (cwd / "other.exe").write_bytes(b"")
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("PATHEXT", ".COM;.EXE")
    find = sandbox._find_program_windows
    assert find("tool", str(bin_dir)) == str(bin_dir / "tool.exe")
    assert find("tool.exe", str(bin_dir)) == str(bin_dir / "tool.exe")
    assert find("other", str(bin_dir)) is None  # the current folder is not searched
    assert find("other", os.pathsep.join([".", "", str(bin_dir)])) is None  # nor a relative PATH entry
    assert find("missing", str(bin_dir)) is None
    full = str(cwd / "other.exe")
    assert find(full, "") == full  # a name with a folder part is kept as it is


def test_host_environment_is_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QA_TEST_HOST_TOKEN", "do-not-leak")
    code = "import os; print(sorted(os.environ))"
    result = HostRunner().run([PY, "-c", code], cwd=tmp_path, env={"GIVEN": "yes"})
    assert "QA_TEST_HOST_TOKEN" not in result.stdout
    assert "HOME" not in result.stdout
    assert "'GIVEN'" in result.stdout
    assert "'PATH'" in result.stdout


def test_host_output_cap_keeps_the_end(tmp_path: Path) -> None:
    code = "import sys; sys.stdout.write('a' * 1_500_000 + 'END')"
    result = HostRunner().run([PY, "-c", code], cwd=tmp_path)
    assert len(result.stdout) == sandbox.OUTPUT_CAP_BYTES
    assert result.stdout.endswith("aEND")


def test_host_refuses_bad_env_name(tmp_path: Path) -> None:
    with pytest.raises(RunnerError):
        HostRunner().run([PY, "-c", "pass"], cwd=tmp_path, env={"A=B": "x"})


# ---------- PodmanRunner (fake process starter) ----------


class FakeStarter:
    def __init__(self, output: ProcessOutput | None = None) -> None:
        self.output = output or ProcessOutput(0, "out", "err")
        self.calls: list[tuple[list[str], float]] = []

    def __call__(self, argv: Sequence[str], timeout_s: float) -> ProcessOutput:
        self.calls.append((list(argv), timeout_s))
        if len(self.calls) > 1:  # the "podman kill" call
            return ProcessOutput(0, "", "")
        return self.output


LINUX_ONLY = "the podman sandbox is Linux only: a Windows path cannot be mounted at the same path"
not_on_windows = pytest.mark.skipif(os.name == "nt", reason=LINUX_ONLY)


@pytest.fixture
def not_root(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name == "nt":
        pytest.skip(LINUX_ONLY)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)


def _podman(starter: FakeStarter, **kwargs: object) -> PodmanRunner:
    return PodmanRunner("img:1", starter=starter, **kwargs)  # type: ignore[arg-type]


def test_podman_exact_argv(tmp_path: Path, not_root: None) -> None:
    ro = tmp_path / "ro"
    rw = tmp_path / "rw"
    cwd = tmp_path / "cwd"
    for d in (ro, rw, cwd):
        d.mkdir()
    starter = FakeStarter()
    runner = _podman(starter, memory="1g", cpus=1.5, pids_limit=64)
    result = runner.run(
        ["pytest", "-q"], cwd=cwd, writable_dirs=[rw], readonly_dirs=[ro], timeout_s=30, env={"A": "1", "B": "x y"}
    )
    argv, timeout = starter.calls[0]
    name = argv[argv.index("--name") + 1]
    assert name.startswith("qa-") and len(name) == 19
    assert argv == [
        "podman", "run", "--rm", "--name", name,
        "--pull", "never",
        "--network", "none",
        "--read-only",
        "--cap-drop", "all",
        "--security-opt", "no-new-privileges",
        "--http-proxy=false",
        "--pids-limit", "64",
        "--memory", "1g",
        "--cpus", "1.5",
        "--tmpfs", "/tmp",
        "--volume", f"{cwd}:{cwd}:ro",
        "--volume", f"{ro}:{ro}:ro",
        "--volume", f"{rw}:{rw}:rw",
        "--workdir", str(cwd),
        "--env", "A=1",
        "--env", "B=x y",
        "img:1", "pytest", "-q",
    ]  # fmt: skip
    assert timeout == 30.0
    assert len(starter.calls) == 1
    assert (result.exit_code, result.stdout, result.stderr) == (0, "out", "err")
    assert result.argv == ["pytest", "-q"]
    assert runner.level is SandboxLevel.BASIC
    assert runner.describe() == "sandbox: basic (rootless podman, no network)"
    assert isinstance(runner, CommandRunner)


def test_podman_gvisor_argv_and_level(tmp_path: Path, not_root: None) -> None:
    starter = FakeStarter()
    runner = _podman(starter, gvisor_runtime="/usr/bin/runsc", podman="/usr/bin/podman")
    runner.run(["true"], cwd=tmp_path)
    argv = starter.calls[0][0]
    assert argv[:4] == ["/usr/bin/podman", "--runtime", "/usr/bin/runsc", "run"]
    assert runner.level is SandboxLevel.GVISOR
    assert "gvisor" in runner.describe()


def test_podman_host_env_is_not_passed(tmp_path: Path, not_root: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QA_TEST_HOST_TOKEN", "do-not-leak")
    starter = FakeStarter()
    _podman(starter).run(["true"], cwd=tmp_path)
    argv = starter.calls[0][0]
    assert "--env" not in argv and "--env-host" not in argv
    assert not any("do-not-leak" in a or "QA_TEST_HOST_TOKEN" in a for a in argv)


def test_podman_writable_cwd_is_mounted_once_rw(tmp_path: Path, not_root: None) -> None:
    starter = FakeStarter()
    _podman(starter).run(["true"], cwd=tmp_path, writable_dirs=[tmp_path])
    argv = starter.calls[0][0]
    assert argv.count("--volume") == 1
    assert f"{tmp_path}:{tmp_path}:rw" in argv


@not_on_windows
def test_podman_refuses_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with pytest.raises(RunnerError, match="root"):
        PodmanRunner("img:1")
    assert PodmanRunner("img:1", allow_root=True).level is SandboxLevel.BASIC


@pytest.mark.parametrize("image", ["", "--privileged", "a b"])
def test_podman_refuses_bad_image(image: str, not_root: None) -> None:
    with pytest.raises(RunnerError):
        PodmanRunner(image)


def test_podman_refuses_bad_mounts(tmp_path: Path, not_root: None) -> None:
    colon = tmp_path / "a:rw"
    newline = tmp_path / "a\nb"
    colon.mkdir()
    newline.mkdir()
    starter = FakeStarter()
    runner = _podman(starter)
    bad_paths = [Path("relative"), tmp_path / "missing", colon, newline, tmp_path / ".." / tmp_path.name]
    for bad in bad_paths:
        with pytest.raises(RunnerError):
            runner.run(["true"], cwd=tmp_path, readonly_dirs=[bad])
        with pytest.raises(RunnerError):
            runner.run(["true"], cwd=tmp_path, writable_dirs=[bad])
    with pytest.raises(RunnerError):
        runner.run(["true"], cwd=colon)
    assert starter.calls == []


@pytest.mark.parametrize("name", ["A=B", "1A", "", "A B", "A-B"])
def test_podman_refuses_bad_env_name(name: str, tmp_path: Path, not_root: None) -> None:
    starter = FakeStarter()
    with pytest.raises(RunnerError):
        _podman(starter).run(["true"], cwd=tmp_path, env={name: "v"})
    assert starter.calls == []


def test_podman_refuses_empty_argv(tmp_path: Path, not_root: None) -> None:
    with pytest.raises(RunnerError):
        _podman(FakeStarter()).run([], cwd=tmp_path)


def test_podman_exit_codes(tmp_path: Path, not_root: None) -> None:
    failing = _podman(FakeStarter(ProcessOutput(2, "", "tests failed"))).run(["x"], cwd=tmp_path)
    assert failing.exit_code == 2 and not failing.timed_out
    missing = _podman(FakeStarter(ProcessOutput(127, "", "not found"))).run(["x"], cwd=tmp_path)
    assert missing.exit_code == EXIT_NOT_FOUND
    with pytest.raises(RunnerError, match="no such image"):
        _podman(FakeStarter(ProcessOutput(125, "", "Error: no such image\n"))).run(["x"], cwd=tmp_path)


def test_podman_timeout_kills_container_by_name(tmp_path: Path, not_root: None) -> None:
    starter = FakeStarter(ProcessOutput(-9, "partial", "", timed_out=True))
    result = _podman(starter).run(["sleep", "99"], cwd=tmp_path, timeout_s=1)
    assert result.exit_code == EXIT_TIMEOUT and result.timed_out
    assert result.stdout == "partial"
    run_argv = starter.calls[0][0]
    name = run_argv[run_argv.index("--name") + 1]
    assert starter.calls[1][0] == ["podman", "kill", name]


def test_podman_binary_missing_is_runner_error(tmp_path: Path, not_root: None) -> None:
    def starter(argv: Sequence[str], timeout_s: float) -> ProcessOutput:
        raise FileNotFoundError(argv[0])

    with pytest.raises(RunnerError, match="podman"):
        PodmanRunner("img:1", starter=starter).run(["true"], cwd=tmp_path)


# ---------- make_runner ----------


def _fake_which(present: dict[str, str]):  # type: ignore[no-untyped-def]
    return lambda name: present.get(name)


def test_make_runner_none_is_host() -> None:
    assert isinstance(make_runner(SandboxConfig(backend="none")), HostRunner)


def test_make_runner_no_fallback_when_podman_missing(monkeypatch: pytest.MonkeyPatch, not_root: None) -> None:
    monkeypatch.setattr(sandbox.shutil, "which", _fake_which({}))
    with pytest.raises(RunnerError, match="podman was not found"):
        make_runner(SandboxConfig(backend="podman", image="img:1"))


@pytest.mark.parametrize("image", [None, ""])
def test_make_runner_needs_image(image: str | None, monkeypatch: pytest.MonkeyPatch, not_root: None) -> None:
    monkeypatch.setattr(sandbox.shutil, "which", _fake_which({"podman": "/usr/bin/podman"}))
    with pytest.raises(RunnerError, match="image"):
        make_runner(SandboxConfig(backend="podman", image=image))


@pytest.mark.parametrize(
    ("gvisor", "runsc_present", "expected"),
    [
        ("auto", True, SandboxLevel.GVISOR),
        ("auto", False, SandboxLevel.BASIC),
        ("on", True, SandboxLevel.GVISOR),
        ("on", False, None),
        ("off", True, SandboxLevel.BASIC),
    ],
)
def test_make_runner_gvisor_table(
    gvisor: str, runsc_present: bool, expected: SandboxLevel | None, monkeypatch: pytest.MonkeyPatch, not_root: None
) -> None:
    present = {"podman": "/usr/bin/podman"}
    if runsc_present:
        present["runsc"] = "/usr/bin/runsc"
    monkeypatch.setattr(sandbox.shutil, "which", _fake_which(present))
    config = SandboxConfig(backend="podman", image="img:1", gvisor=gvisor)  # type: ignore[arg-type]
    if expected is None:
        with pytest.raises(RunnerError, match="gVisor"):
            make_runner(config)
        return
    runner = make_runner(config)
    assert isinstance(runner, PodmanRunner)
    assert runner.level is expected


@not_on_windows
def test_make_runner_refuses_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(sandbox.shutil, "which", _fake_which({"podman": "/usr/bin/podman"}))
    with pytest.raises(RunnerError, match="root"):
        make_runner(SandboxConfig(backend="podman", image="img:1"))


@pytest.mark.skipif(os.name != "nt", reason="this message is for Windows only")
def test_make_runner_says_that_podman_needs_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    # Also when a podman program is installed on Windows: never a fallback.
    monkeypatch.setattr(sandbox.shutil, "which", _fake_which({"podman": "C:\\podman\\podman.exe"}))
    with pytest.raises(RunnerError, match="needs Linux"):
        make_runner(SandboxConfig(backend="podman", image="img:1"))
