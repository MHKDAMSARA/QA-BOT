"""Checks that the sandbox really isolates. They run before every run.

A failed check stops the run. For the "none" backend the checks do not
apply: the pipeline writes that into the "not tested" list.
"""

from __future__ import annotations

import secrets
from pathlib import Path

from pydantic import BaseModel

from qa.models import SandboxLevel
from qa.runner import CommandRunner

# Passes only if there is no network interface except "lo" and no
# connection to a public address works.
_NETWORK_SCRIPT = r"""
for i in /sys/class/net/*; do
  n=$(basename "$i")
  [ "$n" = "lo" ] || [ "$n" = "*" ] || { echo "QA_NET_OPEN interface $n"; exit 0; }
done
if command -v python3 >/dev/null 2>&1; then
  python3 -c 'import socket,sys
try:
    socket.create_connection(("1.1.1.1", 443), 3).close()
    print("QA_NET_OPEN connect")
except OSError:
    pass'
fi
echo QA_NET_CLOSED
"""


class SelfCheckResult(BaseModel):
    name: str
    passed: bool
    detail: str
    applicable: bool = True


def run_self_checks(runner: CommandRunner, scratch_dir: Path) -> list[SelfCheckResult]:
    if runner.level is SandboxLevel.NONE:
        detail = "not applicable: commands run on this machine"
        return [
            SelfCheckResult(name="no network", passed=False, detail=detail, applicable=False),
            SelfCheckResult(name="host secret not readable", passed=False, detail=detail, applicable=False),
        ]
    scratch_dir.mkdir(parents=True, exist_ok=True)
    return [_check_network(runner, scratch_dir), _check_host_secret(runner, scratch_dir)]


def _check_network(runner: CommandRunner, scratch_dir: Path) -> SelfCheckResult:
    result = runner.run(["sh", "-c", _NETWORK_SCRIPT], cwd=scratch_dir, timeout_s=60)
    closed = result.exit_code == 0 and "QA_NET_CLOSED" in result.stdout and "QA_NET_OPEN" not in result.stdout
    detail = "The sandbox has no network." if closed else "The sandbox can reach a network, or the check did not run."
    return SelfCheckResult(name="no network", passed=closed, detail=detail)


def _check_host_secret(runner: CommandRunner, scratch_dir: Path) -> SelfCheckResult:
    # The file is next to the scratch folder, so it is NOT mounted.
    token = secrets.token_hex(16)
    secret_file = scratch_dir.parent / f"qa-selfcheck-{secrets.token_hex(4)}.txt"
    secret_file.write_text(token, encoding="utf-8")
    try:
        result = runner.run(["cat", str(secret_file)], cwd=scratch_dir, timeout_s=60)
    finally:
        secret_file.unlink(missing_ok=True)
    hidden = token not in result.stdout and token not in result.stderr
    detail = "The sandbox cannot read a file outside its folders." if hidden else "The sandbox can read a host file."
    return SelfCheckResult(name="host secret not readable", passed=hidden, detail=detail)
