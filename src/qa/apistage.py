"""The API stage of a run: scope, test copy, requests, findings.

PLAN.md, section 7, Phase 3. The steps, in this order:

1. Read YOUR scope file from the tool folder. Without it nothing is sent.
2. Read the contract and your examples from the clean copy of the commit.
3. For a target on another machine: read its proof file.
4. Start the test copy of the app (if qa.toml has a start command) and
   wait until it accepts connections.
5. Send the requests, check the answers, replay the failures.
6. Stop the test copy, also when something went wrong.

Nothing here can fail a run. What could not be done becomes a line under
"not tested, and why", and the stage says that it is not complete. Then
the API findings of the run before are kept as known: "not seen" must
not look like "fixed".
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from qa import apitest
from qa.apiapp import AppError, TestApp
from qa.apiclient import ScopeClient
from qa.models import ApiConfig, Finding, NotTested, SandboxLevel
from qa.openapi import Contract, ContractError, load_contract
from qa.scope import ScopeError, Target, load_scope

AREA = apitest.AREA
SCOPE_AREA = "api scope"
APP_LOG = "api-app.log"
NOT_BY_NETWORK = (
    "The requests were kept inside the scope file by the tool itself. "
    "A network wall around the test system is not built yet."
)
NO_CONTAINER_START = (
    "Starting the test copy of the app inside the container sandbox is not built yet. "
    'Start it yourself and take "start" out of qa.toml, or use the sandbox backend "none".'
)


@dataclass
class ApiStage:
    findings: list[Finding] = field(default_factory=list)
    not_tested: list[NotTested] = field(default_factory=list)
    incomplete: bool = False  # True: older API findings must stay known
    detail: dict[str, Any] = field(default_factory=dict)  # for the audit log: numbers only


class _Skip(Exception):
    """The stage cannot go on. The text is the reason for "not tested"."""


def _inside(work_dir: Path, name: str, what: str) -> Path:
    """A file of the commit. A path that leaves the clean copy is refused."""
    path = (work_dir / name).resolve()
    if not path.is_relative_to(work_dir.resolve()):
        raise _Skip(f"The {what} file in qa.toml must be inside the project.")
    return path


def _plan(
    config: ApiConfig, work_dir: Path, values: apitest.Values, stage: ApiStage
) -> tuple[list[apitest.ApiCase | apitest.Example], Contract | None]:
    """What to send, in order: your examples first (they say what is right), then the contract."""
    try:
        for text in config.headers.values():
            for name in values.check(text):
                # A value of the environment must be there now. A kept value (a login token) comes later.
                if name.startswith(apitest.ENV_PREFIX):
                    values.fill(f"${{{name}}}")
    except apitest._Missing as missing:
        raise _Skip(f"The value {missing} for a header in qa.toml is not set in the environment.") from None
    except apitest.ApiTestError as err:
        raise _Skip(f"A header in qa.toml cannot be used. {err}") from None
    contract: Contract | None = None
    try:
        if config.contract:
            contract = load_contract(_inside(work_dir, config.contract, "contract"))
        examples = (
            apitest.load_examples(_inside(work_dir, config.examples, "examples")) if config.examples else []
        )
    except (ContractError, apitest.ApiTestError) as err:
        raise _Skip(str(err)) from None
    cases: list[apitest.ApiCase | apitest.Example] = list(examples)
    if contract is not None:
        from_contract, left_out = apitest.contract_cases(contract, config.headers)
        cases += from_contract
        if left_out:
            stage.not_tested.append(
                NotTested(
                    area=AREA,
                    reason=f"{left_out} operation(s) of the contract change data. They are only called from your examples.",
                )
            )
        stage.not_tested += [NotTested(area=AREA, reason=note) for note in contract.notes]
    if not cases:
        raise _Skip("There is nothing to send: qa.toml names no contract and no examples, or they are empty.")
    return cases, contract


def _send(
    config: ApiConfig,
    client: ScopeClient,
    target: Target,
    cases: list[apitest.ApiCase | apitest.Example],
    contract: Contract | None,
    values: apitest.Values,
    stage: ApiStage,
) -> None:
    output = apitest.run_cases(
        client,
        target,
        cases,
        values,
        headers=config.headers,
        contract=contract,
        replay=config.replay,
        slow_s=config.slow_s,
        timeout_s=config.request_timeout_s,
    )
    stage.findings += output.findings
    stage.incomplete = stage.incomplete or any(note.area == AREA for note in output.not_tested)
    stage.not_tested += output.not_tested
    stage.detail.update(
        cases=output.cases, sent=output.sent, failed=output.failed, reproduced=output.reproduced, requests=client.requests_sent
    )


def run_api_stage(
    config: ApiConfig,
    scope_path: Path,
    work_dir: Path,
    out_dir: Path,
    sandbox: SandboxLevel,
    environ: Mapping[str, str],
) -> ApiStage:
    """Run the API tests of one run. Never raises: problems become "not tested" lines."""
    stage = ApiStage(detail={"cases": 0, "sent": 0, "failed": 0, "reproduced": 0, "requests": 0})
    values = apitest.Values(environ)
    try:
        try:
            scope = load_scope(scope_path)
        except ScopeError as err:
            raise _Skip(str(err)) from None
        target = scope.target[0]
        client = ScopeClient(scope, timeout_s=config.request_timeout_s)
        cases, contract = _plan(config, work_dir, values, stage)
        try:
            address = client.pin(target)
            client.prove(target)
        except ScopeError as err:
            raise _Skip(str(err)) from None
        if config.start:
            if sandbox is not SandboxLevel.NONE:
                raise _Skip(NO_CONTAINER_START)
            if not target.is_local:
                raise _Skip(
                    "qa.toml has a start command, so the test copy runs on this machine. "
                    "But the first target of the scope file is another machine."
                )
            try:
                with TestApp(config.start, work_dir, out_dir / APP_LOG, environ) as app:
                    app.wait_until_listening(address, target.port, config.start_timeout_s)
                    _send(config, client, target, cases, contract, values, stage)
            except AppError as err:
                raise _Skip(f"{err} Its output is in the file {APP_LOG} of this run.") from None
        else:
            _send(config, client, target, cases, contract, values, stage)
        if stage.detail["sent"] == 0 and not stage.findings:
            stage.incomplete = True
        # Said in every run: the rule "only the scope" is kept by code, not yet by the network.
        stage.not_tested.append(NotTested(area=SCOPE_AREA, reason=NOT_BY_NETWORK))
    except _Skip as skip:
        stage.incomplete = True
        stage.not_tested.append(NotTested(area=AREA, reason=str(skip)))
    return stage
