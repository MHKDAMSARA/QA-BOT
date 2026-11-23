"""Checks that the sandbox really isolates. Run them before trusting it."""

from __future__ import annotations

import secrets
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from qa.models import SandboxLevel
from qa.runner import EXIT_NOT_FOUND, CommandResult, CommandRunner

CHECK_NO_NETWORK = "no network"
CHECK_HOST_SECRET = "host secret not readable"
NOT_APPLICABLE = "not applicable: commands run on the host"
CHECK_TIMEOUT_S = 60

# A fixed public address. The check passes only when nothing connects.
_PROBE_IP = "1.1.1.1"
_PROBE_PORT = 443

# Plain POSIX sh. It prints marker lines; the Python code decides.
_NETWORK_SCRIPT = f"""
for i in /sys/class/net/*; do
  [ -e "$i" ] || continue
  n=${{i##*/}}
  [ "$n" = lo ] || echo "QA_NET_IFACE $n"
done
probes=0
if command -v python3 >/dev/null 2>&1; then
  probes=1
  python3 -c 'import socket
s = socket.socket()
s.settimeout(5)
try:
    s.connect(("{_PROBE_IP}", {_PROBE_PORT}))
    print("QA_NET_CONNECTED")
except OSError:
    pass' 2>/dev/null
fi
if command -v bash >/dev/null 2>&1; then
  probes=1
  if bash -c 'exec 3<>/dev/tcp/{_PROBE_IP}/{_PROBE_PORT}' 2>/dev/null; then echo QA_NET_CONNECTED; fi
fi
[ "$probes" = 1 ] || echo QA_NET_NO_PROBE
echo QA_NET_DONE
"""


@dataclass(frozen=True)
class SelfCheckResult:
    name: str
    passed: bool
    detail: str
    # False: the check makes no sense for this runner (level "none"). The
    # pipeline reports it as "not tested" and does not stop.
    applicable: bool = True


def run_self_checks(runner: CommandRunner, scratch_dir: Path) -> list[SelfCheckResult]:
    """Run all isolation checks. ``scratch_dir`` must exist; its parent
    must be writable and must NOT be mounted into the sandbox."""
    if runner.level == SandboxLevel.NONE:
        return [
            SelfCheckResult(name, passed=False, detail=NOT_APPLICABLE, applicable=False)
            for name in (CHECK_NO_NETWORK, CHECK_HOST_SECRET)
        ]
    return [check_no_network(runner, scratch_dir), check_host_secret(runner, scratch_dir)]


def _did_not_run(result: CommandResult) -> str | None:
    """A check that could not run must fail, not pass by accident."""
    if result.timed_out:
        return "the check did not finish in time"
    if result.exit_code == EXIT_NOT_FOUND:
        return f"the check could not run: {result.argv[0]} is missing in the sandbox"
    return None


def check_no_network(runner: CommandRunner, scratch_dir: Path) -> SelfCheckResult:
    result = runner.run(["sh", "-c", _NETWORK_SCRIPT], cwd=scratch_dir, timeout_s=CHECK_TIMEOUT_S)
    lines = result.stdout.splitlines()
    problem = _did_not_run(result)
    if problem is None and (result.exit_code != 0 or "QA_NET_DONE" not in lines):
        problem = "the check did not run to the end"
    if problem is None and "QA_NET_CONNECTED" in lines:
        problem = "the sandbox reached the internet"
    if problem is None and any(line.startswith("QA_NET_IFACE") for line in lines):
        problem = "the sandbox has a network interface"
    if problem is not None:
        return SelfCheckResult(CHECK_NO_NETWORK, False, problem)
    if "QA_NET_NO_PROBE" in lines:
        return SelfCheckResult(CHECK_NO_NETWORK, True, "no network interface (no tool to try a connection)")
    return SelfCheckResult(CHECK_NO_NETWORK, True, "no network interface, no connection possible")


def check_host_secret(runner: CommandRunner, scratch_dir: Path) -> SelfCheckResult:
    # The folder is next to scratch_dir, so it is not mounted in the sandbox.
    secret_dir = Path(tempfile.mkdtemp(prefix="qa-selfcheck-", dir=scratch_dir.parent))
    try:
        token = secrets.token_hex(16)
        secret_file = secret_dir / "secret.txt"
        secret_file.write_text(token + "\n", encoding="utf-8")
        result = runner.run(["cat", str(secret_file)], cwd=scratch_dir, timeout_s=CHECK_TIMEOUT_S)
    finally:
        shutil.rmtree(secret_dir, ignore_errors=True)
    problem = _did_not_run(result)
    if problem is None and token in result.stdout + result.stderr:
        problem = "the sandbox could read a file of the host"
    if problem is not None:
        return SelfCheckResult(CHECK_HOST_SECRET, False, problem)
    return SelfCheckResult(CHECK_HOST_SECRET, True, "a host file outside the mounts is not readable")
