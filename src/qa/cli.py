"""The "qa" command: init, doctor, run, report, ask, review, model.

An expected problem (no config file, not a git repository, sandbox not
available) gives one simple sentence and exit code 2, never a traceback.
"""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from qa import backup as backups
from qa import chat, evalset, hook, hub, hubauth, labels, notify, recipes, review, runqueue, scope
from qa.checkout import CheckoutError, commit_id
from qa.config import ConfigError, load_config, write_default_config
from qa.doctor import collect, render_text
from qa.index import index_file
from qa.llm import LlmClient, LlmError
from qa.modelcheck import render_check, run_check
from qa.models import FindingKind, JobStatus, ReviewChoice, RunReport, Severity
from qa.paths import QaPaths, default_paths
from qa.pipeline import EXIT_FAILED, run_pipeline
from qa.report import render_html, render_markdown, render_text_summary
from qa.store import Store, StoreError

app = typer.Typer(
    help="Local QA pipeline: runs tests and scanners and reports what is new.",
    no_args_is_help=True,
    add_completion=False,
    # A traceback that shows local variables could print a secret.
    pretty_exceptions_show_locals=False,
)
ask_app = typer.Typer(
    help="Ask one of the fixed questions. The answer is evidence from the stored runs and the code index.",
    no_args_is_help=True,
)
review_app = typer.Typer(
    help="The review list: findings that wait for your decision.",
    no_args_is_help=True,
)
model_app = typer.Typer(
    help='The local model of a project (the "llm" part of qa.toml).',
    no_args_is_help=True,
)
eval_app = typer.Typer(
    help="Your private test set for the chat, and its scorecard.",
    no_args_is_help=True,
)
project_app = typer.Typer(
    help="The projects that may be run from the queue and at night.",
    no_args_is_help=True,
)
hook_app = typer.Typer(
    help="The git hook that asks for a run when you push.",
    no_args_is_help=True,
)
queue_app = typer.Typer(
    help="The runs that wait for the worker.",
    no_args_is_help=True,
)
app.add_typer(ask_app, name="ask")
app.add_typer(review_app, name="review")
app.add_typer(model_app, name="model")
app.add_typer(eval_app, name="eval")
scope_app = typer.Typer(
    help="The scope file: the test systems that the tool may send requests to.",
    no_args_is_help=True,
)
hub_app = typer.Typer(
    help="The web hub: runs, review and questions from a phone or a laptop.",
    no_args_is_help=True,
)
app.add_typer(project_app, name="project")
app.add_typer(hook_app, name="hook")
app.add_typer(queue_app, name="queue")
app.add_typer(scope_app, name="scope")
app.add_typer(hub_app, name="hub")
lab_app = typer.Typer(
    help="The test lab: fresh Docker test machines for desktop apps (Linux, and Windows programs in Wine).",
    no_args_is_help=True,
)
app.add_typer(lab_app, name="lab")


@app.callback()
def _prepare_output() -> None:
    """Local QA pipeline: runs tests and scanners and reports what is new."""
    # A report or an answer can hold any character. When the output goes
    # to a file or a pipe, Windows uses an old character set that does not
    # have them all. Such a character is then printed as "?" and the
    # command does not stop with an error.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")


class Trigger(StrEnum):
    MANUAL = "manual"
    PUSH = "push"
    NIGHTLY = "nightly"


class ReportFormat(StrEnum):
    TEXT = "text"
    MD = "md"
    HTML = "html"


_RENDER = {
    ReportFormat.TEXT: render_text_summary,
    ReportFormat.MD: render_markdown,
    ReportFormat.HTML: render_html,
}


def _stop(message: str) -> NoReturn:
    """Print one sentence and end with exit code 2."""
    typer.echo(message, err=True)
    raise typer.Exit(code=EXIT_FAILED)


@app.command()
def init(path: Annotated[Path, typer.Argument(help="The project folder.")] = Path(".")) -> None:
    """Write a qa.toml template into the project folder."""
    folder = path.resolve()
    try:
        created = write_default_config(folder, folder.name)
    except ConfigError as err:
        _stop(str(err))
    typer.echo(f"Created {created}. Read it and set the sandbox before the first run.")


@app.command()
def doctor() -> None:
    """Show what this machine has and which features are ON or OFF."""
    typer.echo(render_text(collect()), nl=False)


@app.command()
def run(
    project: Annotated[Path, typer.Option("--project", help="The project folder with qa.toml.")] = Path("."),
    commit: Annotated[str, typer.Option("--commit", help="The commit to test.")] = "HEAD",
    trigger: Annotated[Trigger, typer.Option("--trigger", help="What started the run.")] = Trigger.MANUAL,
) -> None:
    """Test and scan one commit. Exit code: 0 nothing new, 1 new findings, 2 failed."""
    try:
        result = run_pipeline(project, default_paths(), commit=commit, trigger=trigger.value)
    except KeyboardInterrupt:
        _stop("The run was stopped.")
    except Exception as exc:  # noqa: BLE001
        # Only the class name: the text of an unknown error could hold a secret.
        _stop(f"The run failed with an unexpected error ({type(exc).__name__}).")
    if result.summary:
        typer.echo(result.summary, nl=False)
    if result.markdown_path is not None and result.html_path is not None:
        typer.echo(f"Report (Markdown): {result.markdown_path}")
        typer.echo(f"Report (HTML): {result.html_path}")
    if result.message:
        typer.echo(result.message, err=True)
    raise typer.Exit(code=result.exit_code)


@app.command("auto")
def auto_command(
    path: Annotated[Path, typer.Argument(help="The project folder (a git repository).")] = Path("."),
    no_sandbox: Annotated[
        bool,
        typer.Option(
            "--no-sandbox",
            help="When a new qa.toml is written: run directly on this machine, not isolated. Needed on Windows.",
        ),
    ] = False,
) -> None:
    """Do everything for one project: settings if they are missing, the full run, and the report."""
    folder = path.resolve()
    paths = default_paths()
    config_file = folder / "qa.toml"
    if not config_file.exists():
        try:
            write_default_config(folder, folder.name)
            if no_sandbox:
                # You said so with --no-sandbox. The tool never makes this choice by itself.
                text = config_file.read_text(encoding="utf-8")
                config_file.write_text(text.replace('backend = "podman"', 'backend = "none"', 1), encoding="utf-8")
            # The built-in code audit needs no program and only reads: "qa auto" turns it on.
            text = config_file.read_text(encoding="utf-8")
            code_off = "never shown or kept.\nenabled = false"
            config_file.write_text(text.replace(code_off, "never shown or kept.\nenabled = true", 1), encoding="utf-8")
        except (ConfigError, OSError) as err:
            _stop(str(err))
        typer.echo(f"Step 1: settings written: {config_file}")
    else:
        typer.echo(f"Step 1: settings found: {config_file}")
    try:
        runqueue.register(paths, folder)
        typer.echo("Step 2: the project is on the list for the dashboard, the queue and the nightly run.")
    except runqueue.QueueError as err:
        _stop(str(err))
    typer.echo("Step 3: tests, scanners and every check that qa.toml turns on. This can take some minutes.")
    try:
        result = run_pipeline(folder, paths)
    except KeyboardInterrupt:
        _stop("The run was stopped.")
    except Exception as exc:  # noqa: BLE001
        _stop(f"The run failed with an unexpected error ({type(exc).__name__}).")
    if result.summary:
        typer.echo(result.summary, nl=False)
    if result.message:
        typer.echo(result.message, err=True)
    if result.html_path is not None:
        typer.echo(f"Step 4: the report: {result.html_path}")
        typer.echo('See everything on the dashboard: "qa hub serve", then open http://127.0.0.1:8765')
    raise typer.Exit(code=result.exit_code)


def _load_report(store: Store, project: Path, run_id: int | None) -> RunReport:
    if run_id is not None:
        try:
            return store.build_report(run_id)
        except KeyError:
            _stop(f"There is no run with the ID {run_id}.")
    try:
        name = load_config(project.resolve()).project.name
    except ConfigError as err:
        _stop(str(err))
    last = store.last_run(name)
    if last is None:
        _stop('There is no finished run of this project yet. Use "qa run" first.')
    return store.build_report(last.id)


@app.command()
def report(
    project: Annotated[Path, typer.Option("--project", help="The project folder with qa.toml.")] = Path("."),
    run_id: Annotated[int | None, typer.Option("--run", help="Run ID. Default: the last finished run.")] = None,
    output_format: Annotated[ReportFormat, typer.Option("--format", help="text, md or html.")] = ReportFormat.TEXT,
) -> None:
    """Print the report of the last (or the given) run from the store."""
    paths = default_paths()
    if not paths.store.is_file():
        _stop('There is no store yet. Use "qa run" first.')
    try:
        with Store.open(paths.store) as store:
            data = _load_report(store, project, run_id)
    except StoreError as err:
        _stop(f"The store cannot be opened. {err}")
    except sqlite3.Error:
        _stop("The store cannot be read.")
    typer.echo(_RENDER[output_format](data), nl=False)


# --------------------------------------------------------------------------
# qa ask and qa review: both read the store of one project
# --------------------------------------------------------------------------

ProjectOption = Annotated[Path, typer.Option("--project", help="The project folder with qa.toml.")]
RunOption = Annotated[int | None, typer.Option("--run", help="Run ID. Default: the last finished run.")]


@contextmanager
def _project_store(project: Path) -> Iterator[tuple[Store, str, QaPaths]]:
    """Open the store for one project: (store, project name, tool folders)."""
    paths = default_paths()
    if not paths.store.is_file():
        _stop('There is no store yet. Use "qa run" first.')
    try:
        name = load_config(project.resolve()).project.name
    except ConfigError as err:
        _stop(str(err))
    try:
        with Store.open(paths.store) as store:
            yield store, name, paths
    except StoreError as err:
        _stop(f"The store cannot be opened. {err}")
    except sqlite3.Error:
        _stop("The store cannot be read.")


ExplainOption = Annotated[
    bool,
    typer.Option("--explain", help="Also let the local model write a short summary of the evidence."),
]

MODEL_OFF = (
    "The local model is OFF for this project. "
    'To use it, set enabled = true and the name of the model in the [llm] part of qa.toml.'
)
WAIT_NOTE = "Asking the local model. On a machine without a GPU this can take a minute or more."
CHECK_NOTE = "Testing the local model. On a machine without a GPU this can take a minute or more."


def _context(store: Store, name: str, project: Path, paths: QaPaths) -> recipes.Context:
    """What the recipes may read for this project."""
    return recipes.Context(
        store=store,
        project=name,
        project_dir=project.resolve(),
        index_path=index_file(paths.index, name),
    )


def _llm_client(project: Path, paths: QaPaths) -> LlmClient:
    """The gateway to the model of this project. Stops with one sentence if there is none."""
    try:
        config = load_config(project.resolve()).llm
    except ConfigError as err:
        _stop(str(err))
    if not config.enabled:
        _stop(MODEL_OFF)
    try:
        return LlmClient(config, paths.llm_log)
    except LlmError as err:
        _stop(str(err))


def _ask(
    project: Path,
    recipe: Callable[[recipes.Context], recipes.Answer],
    explain: bool = False,
    question: str | None = None,
    client: LlmClient | None = None,
) -> None:
    """Print the evidence for one question. With ``explain``, the local
    model then writes a short summary of it. The evidence comes first, so
    you have it also when the model cannot be asked."""
    with _project_store(project) as (store, name, paths):
        try:
            answer = recipe(_context(store, name, project, paths))
        except recipes.AskError as err:
            _stop(str(err))
    wants_summary = explain and bool(answer.evidence)
    typer.echo(recipes.render_answer(answer, summary_follows=wants_summary), nl=False)
    if not wants_summary:
        return
    client = client if client is not None else _llm_client(project, paths)
    typer.echo(WAIT_NOTE, err=True)
    try:
        summary = chat.summarize(client, answer, question)
    except LlmError as err:
        _stop(str(err))
    if summary is not None:
        typer.echo("")
        typer.echo(chat.render_summary(summary), nl=False)


@ask_app.command("auto")
def ask_auto(
    words: Annotated[list[str], typer.Argument(help="Your question, in your own words.")],
    project: ProjectOption = Path("."),
    run_id: RunOption = None,
) -> None:
    """Ask in your own words. The local model picks the question type and writes a short summary."""
    question = " ".join(words)
    paths = default_paths()
    if not paths.store.is_file():
        _stop('There is no store yet. Use "qa run" first.')
    client = _llm_client(project, paths)
    typer.echo(WAIT_NOTE, err=True)
    try:
        route = chat.pick_recipe(client, question)
    except (LlmError, recipes.AskError) as err:
        _stop(str(err))
    typer.echo(chat.render_route(route))
    _ask(project, lambda context: chat.run_route(context, route, run_id), True, question, client)


@ask_app.command("summary")
def ask_summary(project: ProjectOption = Path("."), run_id: RunOption = None, explain: ExplainOption = False) -> None:
    """What happened in a run?"""
    _ask(project, lambda context: recipes.summary(context, run_id), explain)


@ask_app.command("why-failed")
def ask_why_failed(
    test: Annotated[str, typer.Argument(help="The ID of the test, or a part of it.")],
    project: ProjectOption = Path("."),
    run_id: RunOption = None,
    explain: ExplainOption = False,
) -> None:
    """Why did a test fail?"""
    _ask(project, lambda context: recipes.why_failed(context, test, run_id), explain)


@ask_app.command("changed")
def ask_changed(project: ProjectOption = Path("."), run_id: RunOption = None, explain: ExplainOption = False) -> None:
    """What changed since the last green run?"""
    _ask(project, lambda context: recipes.changed(context, run_id), explain)


@ask_app.command("flaky")
def ask_flaky(
    project: ProjectOption = Path("."),
    runs: Annotated[int, typer.Option("--runs", min=1, help="How many of the last runs to look at.")] = 20,
    explain: ExplainOption = False,
) -> None:
    """Which tests are flaky?"""
    _ask(project, lambda context: recipes.flaky(context, runs), explain)


@ask_app.command("coverage-gaps")
def ask_coverage_gaps(
    project: ProjectOption = Path("."),
    path: Annotated[str, typer.Option("--path", help="Only files whose path starts with this.")] = "",
    top: Annotated[int, typer.Option("--top", min=1, help="How many files to show.")] = 10,
    run_id: RunOption = None,
    explain: ExplainOption = False,
) -> None:
    """Where are the coverage gaps?"""
    _ask(project, lambda context: recipes.coverage_gaps(context, path, top, run_id), explain)


@ask_app.command("findings")
def ask_findings(
    project: ProjectOption = Path("."),
    severity: Annotated[Severity | None, typer.Option("--severity", help="Only this severity.")] = None,
    kind: Annotated[FindingKind | None, typer.Option("--kind", help="Only this kind of finding.")] = None,
    include_decided: Annotated[bool, typer.Option("--all", help="Also findings that you accepted or rejected.")] = False,
    top: Annotated[int, typer.Option("--top", min=1, help="How many findings to show.")] = 15,
    run_id: RunOption = None,
    explain: ExplainOption = False,
) -> None:
    """Which findings are open?"""
    _ask(project, lambda context: recipes.findings(context, severity, kind, include_decided, top, run_id), explain)


@ask_app.command("slowest")
def ask_slowest(
    project: ProjectOption = Path("."),
    top: Annotated[int, typer.Option("--top", min=1, help="How many tests to show.")] = 10,
    run_id: RunOption = None,
    explain: ExplainOption = False,
) -> None:
    """Which tests are the slowest?"""
    _ask(project, lambda context: recipes.slowest(context, top, run_id), explain)


@ask_app.command("not-tested")
def ask_not_tested(project: ProjectOption = Path("."), run_id: RunOption = None, explain: ExplainOption = False) -> None:
    """What was not tested, and why?"""
    _ask(project, lambda context: recipes.not_tested(context, run_id), explain)


@ask_app.command("code")
def ask_code(
    words: Annotated[list[str], typer.Argument(help="Words or a function name to look for.")],
    project: ProjectOption = Path("."),
    top: Annotated[int, typer.Option("--top", min=1, help="How many pieces of code to show.")] = 6,
    explain: ExplainOption = False,
) -> None:
    """Where is this in the code? (keyword search in the code index)"""
    _ask(project, lambda context: recipes.code(context, " ".join(words), top), explain)


FileOption = Annotated[
    Path | None,
    typer.Option("--file", help="The test set file. Default: one file per project in the tool folder."),
]


def _eval_path(project: Path, paths: QaPaths, file: Path | None) -> tuple[str, Path]:
    """(project name, test set file)."""
    try:
        name = load_config(project.resolve()).project.name
    except ConfigError as err:
        _stop(str(err))
    return name, (file.resolve() if file is not None else evalset.eval_file(paths.evals, name))


@eval_app.command("init")
def eval_init(project: ProjectOption = Path("."), file: FileOption = None) -> None:
    """Write a first test set for the chat. An existing file is never changed."""
    _name, path = _eval_path(project, default_paths(), file)
    try:
        evalset.write_starter(path)
    except evalset.EvalError as err:
        _stop(str(err))
    typer.echo(f"Created {path}.")
    typer.echo('Read it, set your pass mark and change the questions to fit your project. Then use "qa eval run".')


@eval_app.command("run")
def eval_run(project: ProjectOption = Path("."), file: FileOption = None) -> None:
    """Ask every case of the test set and print the scorecard. Exit code: 0 pass mark reached, 1 not reached, 2 failed."""
    paths = default_paths()
    name, path = _eval_path(project, paths, file)
    try:
        eval_set = evalset.load_set(path)
    except evalset.EvalError as err:
        _stop(str(err))
    client = _llm_client(project, paths)
    cases: list[evalset.LabelCase] = []
    if paths.store.is_file():
        with _project_store(project) as (store, _name, _paths):
            try:
                cases = evalset.label_cases(_context(store, name, project, paths))
            except recipes.AskError as err:
                _stop(str(err))
    total = len(eval_set.question) + len(eval_set.trap) + len(cases)
    typer.echo(f"Asking the local model {total} case(s). Answers that are in the log take no time.", err=True)
    try:
        card = evalset.run_eval(client, eval_set, name, path, cases)
    except LlmError as err:
        _stop(str(err))
    typer.echo(evalset.render_scorecard(card), nl=False)
    if paths.store.is_file():
        try:
            with Store.open(paths.store) as store:
                store.audit("qa", "eval.scorecard", card.model_dump(exclude={"wrong"}))
        except (StoreError, sqlite3.Error):
            _stop("The scorecard could not be written to the audit log of the store.")
    if card.stopped:
        raise typer.Exit(code=EXIT_FAILED)
    raise typer.Exit(code=0 if card.passed else 1)


# --------------------------------------------------------------------------
# The test lab
# --------------------------------------------------------------------------


@lab_app.command("check")
def lab_check() -> None:
    """Show what the test lab of this machine can run: Docker, the machines, Android."""
    from qa.lab.machines import TEMPLATES, Lab

    found = Lab().check(fresh=True)
    if not found["cli"]:
        typer.echo("Docker: not installed. Desktop apps need Docker (Docker Desktop on Windows, docker.io on Linux).")
        raise typer.Exit(1)
    if not found["server"]:
        typer.echo(f"Docker: installed ({found['cli']}), but it cannot be used: {found['why']}")
        raise typer.Exit(1)
    server = found["server"]
    typer.echo(f"Docker: {server.get('version')} on {server.get('os')}/{server.get('arch')}, kernel {server.get('kernel', '?')}, "
               f"{server.get('cpus', '?')} CPUs, {server.get('memory_gb', '?')} GB")
    for name, ok in found["images"].items():
        typer.echo(f"Machine {TEMPLATES[name].title}: {'built' if ok else 'not built yet (qa lab build ' + name + ')'}")
    binder = found["binder"]
    typer.echo("Android (redroid): " + ("possible, the kernel has binder" if binder else
                                       "not possible here, the kernel has no binder" if binder is False else "unknown (build the Linux machine first)"))


@lab_app.command("build")
def lab_build(
    machine: Annotated[str, typer.Argument(help="linux or windows.")] = "linux",
) -> None:
    """Build a test machine now (it is also built on first use). This takes a few minutes."""
    from qa.lab.docker import LabError
    from qa.lab.machines import TEMPLATES, Lab

    if machine not in TEMPLATES:
        _stop(f"There is no machine {machine!r}. Choose one of: {', '.join(TEMPLATES)}.")
    try:
        Lab().ensure(TEMPLATES[machine], typer.echo)
    except LabError as err:
        _stop(str(err))
    typer.echo(f"The {TEMPLATES[machine].title} machine is ready.")


# --------------------------------------------------------------------------
# The web hub, and the stop switch
# --------------------------------------------------------------------------


@hub_app.command("token")
def hub_token() -> None:
    """Make a new login token and show it once. The old token stops working on every device."""
    try:
        token = hubauth.new_token(default_paths().ensure().home)
    except hubauth.HubAuthError as err:
        _stop(str(err))
    typer.echo("The new login token of the hub. It is shown only now:")
    typer.echo(token)
    typer.echo("Type it on the login page of each device. A device that was logged in must log in again.")


@hub_app.command("serve")
def hub_serve(
    port: Annotated[int, typer.Option("--port", min=1024, max=65535, help="The port on this machine.")] = hub.DEFAULT_PORT,
    name: Annotated[
        list[str] | None,
        typer.Option("--name", help="The name of this machine in your private network, if you reach the hub through it."),
    ] = None,
    public: Annotated[
        bool, typer.Option("--public", help="Visitors without a login may use the check of a website (and only that).")
    ] = False,
    behind_proxy: Annotated[
        bool, typer.Option("--behind-proxy", help="The hub runs behind a web server (for example Caddy) on this machine.")
    ] = False,
    model: Annotated[str, typer.Option("--model", help="A local model (Ollama) that adds test cases from your description of an app and writes the summary of a website check, for example qwen2.5:3b.")] = "",
) -> None:
    """Start the hub: the AI QA engineer, the website audit and the code checks. It listens on this machine only. Stop it with Ctrl+C."""
    paths = default_paths()
    if not hubauth.hub_file(paths.home).is_file():
        _stop('There is no login token yet. Use "qa hub token" first.')
    typer.echo(f"The hub listens on http://127.0.0.1:{port} (this machine only). Stop it with Ctrl+C.")
    try:
        hub.serve(paths, port, name or [], public=public, trust_proxy=behind_proxy, model=model)
    except OSError:
        _stop(f"The hub cannot use port {port}. Another program may use it.")


@app.command("stop")
def stop_command() -> None:
    """Stop everything: the worker starts no run until you say "qa resume"."""
    try:
        runqueue.set_stopped(default_paths(), True)
    except runqueue.QueueError as err:
        _stop(str(err))
    typer.echo('Stopped. No run is started from the queue or at night. A run that works now goes on to its end. Use "qa resume" to turn it on again.')


@app.command("resume")
def resume_command() -> None:
    """Turn the stop switch off again."""
    try:
        runqueue.set_stopped(default_paths(), False)
    except runqueue.QueueError as err:
        _stop(str(err))
    typer.echo("Runs are on again.")


# --------------------------------------------------------------------------
# The scope: which systems may get requests
# --------------------------------------------------------------------------


def _scope_path(project: Path, paths: QaPaths) -> Path:
    try:
        name = load_config(project.resolve()).project.name
    except ConfigError as err:
        _stop(str(err))
    return scope.scope_file(paths.scopes, name)


@scope_app.command("init")
def scope_init(project: ProjectOption = Path(".")) -> None:
    """Write a first scope file for this project into the tool folder. An existing file is never changed."""
    path = _scope_path(project, default_paths())
    try:
        scope.write_template(path)
    except scope.ScopeError as err:
        _stop(str(err))
    typer.echo(f"Created {path}.")
    typer.echo("Write your own TEST system into it. Never a production system.")


@scope_app.command("show")
def scope_show(project: ProjectOption = Path(".")) -> None:
    """Show where the scope file of this project is, and what it allows."""
    path = _scope_path(project, default_paths())
    try:
        found = scope.load_scope(path)
    except scope.ScopeError as err:
        _stop(str(err))
    typer.echo(f"Scope file: {path}")
    typer.echo(scope.describe(found), nl=False)


# --------------------------------------------------------------------------
# Runs that start without you: projects, the hook, the queue, the worker
# --------------------------------------------------------------------------

FolderArgument = Annotated[Path, typer.Argument(help="The project folder with qa.toml.")]


@project_app.command("add")
def project_add(path: FolderArgument = Path(".")) -> None:
    """Allow queued and nightly runs for this project."""
    try:
        folder = runqueue.register(default_paths(), path)
    except runqueue.QueueError as err:
        _stop(str(err))
    typer.echo(f"Registered: {folder}")


@project_app.command("list")
def project_list() -> None:
    """Show the registered projects."""
    try:
        projects = runqueue.registered(default_paths())
    except runqueue.QueueError as err:
        _stop(str(err))
    if not projects:
        typer.echo('No project is registered. Use "qa project add".')
    for folder in projects:
        typer.echo(str(folder))


@project_app.command("remove")
def project_remove(path: FolderArgument = Path(".")) -> None:
    """Take a project off the list. Its stored runs stay."""
    try:
        removed = runqueue.unregister(default_paths(), path)
    except runqueue.QueueError as err:
        _stop(str(err))
    if not removed:
        _stop(f"This folder is not on the list: {path.resolve()}")
    typer.echo(f"Removed from the list: {path.resolve()}")


@hook_app.command("install")
def hook_install(project: ProjectOption = Path(".")) -> None:
    """Write the pre-push hook into this repository, and register the project. Run this as yourself."""
    paths = default_paths()
    try:
        folder = runqueue.register(paths, project)
        written = hook.install(folder, paths.queue)
    except (runqueue.QueueError, hook.HookError) as err:
        _stop(str(err))
    typer.echo(f"Hook written: {written}")
    typer.echo('From now on, a push writes a note into the queue. "qa work" runs what waits there.')


@hook_app.command("remove")
def hook_remove(project: ProjectOption = Path(".")) -> None:
    """Remove the hook again, if this tool wrote it."""
    try:
        removed = hook.remove(project)
    except hook.HookError as err:
        _stop(str(err))
    typer.echo(f"Hook removed: {removed}" if removed is not None else "There is no hook to remove.")


@hook_app.command("show")
def hook_show(project: ProjectOption = Path(".")) -> None:
    """Print the hook, so you can read it or add its lines to your own hook."""
    try:
        typer.echo(hook.hook_script(default_paths().queue, project), nl=False)
    except hook.HookError as err:
        _stop(str(err))


@queue_app.command("add")
def queue_add(
    project: ProjectOption = Path("."),
    commit: Annotated[str, typer.Option("--commit", help="The commit to test.")] = "HEAD",
) -> None:
    """Ask for a run of one commit. It runs when the worker ("qa work") comes."""
    paths = default_paths()
    folder = project.resolve()
    try:
        if not runqueue.is_registered(paths, folder):
            _stop('This project is not registered. Use "qa project add" first.')
        note = runqueue.write_note(paths.ensure().queue, folder, commit_id(folder, commit))
    except (runqueue.QueueError, CheckoutError) as err:
        _stop(str(err))
    typer.echo(f"Note written: {note.name}")


@queue_app.command("list")
def queue_list() -> None:
    """Show what waits: notes that the worker has not read yet, and queued runs."""
    paths = default_paths()
    notes = runqueue.waiting_notes(paths.queue)
    typer.echo(f"{len(notes)} note(s) wait for the worker.")
    if not paths.store.is_file():
        return
    try:
        with Store.open(paths.store) as store:
            jobs = store.jobs_with_status(JobStatus.QUEUED)
    except (StoreError, sqlite3.Error):
        _stop("The store cannot be read.")
    typer.echo(f"{len(jobs)} run(s) are in the queue.")
    for job in jobs:
        folder, commit, trigger = runqueue.job_facts(job)
        name = Path(folder).name or folder
        typer.echo(f"  job {job.id}: {name} commit {commit[:10]} ({trigger}), since {job.created_at}")


def _audit(paths: QaPaths, action: str, detail: dict[str, object]) -> None:
    """Write one line to the audit log, if there is a store. A problem here never stops the command."""
    if not paths.store.is_file():
        return
    try:
        with Store.open(paths.store) as store:
            store.audit("qa", action, dict(detail))
    except (StoreError, sqlite3.Error):
        typer.echo("Problem: the audit log could not be written.", err=True)


def _push_message(result: runqueue.JobResult) -> str:
    """Send the push message for one run, if the project wants one. Returns a problem sentence or ""."""
    try:
        address = load_config(Path(result.project)).notify.ntfy_url.strip()
    except ConfigError:
        return ""  # the run already failed for this reason
    if not address:
        return ""
    try:
        notify.send(address, notify.message_for(result.exit_code == EXIT_FAILED, result.new_findings))
    except notify.NotifyError as err:
        return f"The push message was not sent. {err}"
    return ""


@app.command()
def work(
    nightly: Annotated[
        bool,
        typer.Option("--nightly", help="First queue a run of every registered project. Then back up and clean."),
    ] = False,
) -> None:
    """Run what waits in the queue, then end. Let a timer of your system start this."""
    paths = default_paths()
    machine = collect()
    problems: list[str] = []

    def after_run(result: runqueue.JobResult) -> None:
        problem = _push_message(result)
        if problem:
            problems.append(problem)

    try:
        report = runqueue.work_once(
            paths,
            nightly=nightly,
            profile=machine.profile,
            capabilities=tuple(machine.capabilities),
            after_run=after_run,
        )
    except (runqueue.QueueError, StoreError) as err:
        _stop(str(err))
    except sqlite3.Error:
        _stop("The store cannot be used.")
    typer.echo(runqueue.render_work(report), nl=False)
    for problem in problems:
        typer.echo(f"Problem: {problem}")
    exit_code = report.exit_code
    if nightly and not report.busy and not report.stopped and paths.store.is_file():
        try:
            info = backups.make_backup(paths)
            typer.echo(backups.render_backup(info), nl=False)
            _audit(paths, "backup.made", {"folder": Path(info.folder).name, "files": len(info.files)})
        except backups.BackupError as err:
            typer.echo(f"Problem: the nightly backup was not made. {err}", err=True)
            exit_code = EXIT_FAILED
        cleaned = backups.clean_old(paths)
        typer.echo(backups.render_clean(cleaned), nl=False)
        _audit(paths, "clean.done", cleaned.model_dump(exclude={"problems"}))
    raise typer.Exit(code=exit_code)


@app.command("backup")
def backup_command(
    to: Annotated[
        Path | None,
        typer.Option("--to", help="The folder for backups, best on another disk. Default: backups in the tool folder."),
    ] = None,
    keep: Annotated[int, typer.Option("--keep", min=1, help="How many backups to keep in that folder.")] = backups.DEFAULT_KEEP,
    pictures: Annotated[bool, typer.Option("--pictures", help="Copy the pictures of the hub's test runs too.")] = False,
    with_passwords: Annotated[
        bool, typer.Option("--with-passwords", help="Copy the passwords of the hub's test accounts and messages too, as plain text."),
    ] = False,
) -> None:
    """Copy the store, the hub's projects and bugs, the model log, the test sets and the project list into a new backup folder."""
    paths = default_paths()
    try:
        info = backups.make_backup(paths, to, keep, pictures=pictures, passwords=with_passwords)
    except backups.BackupError as err:
        _stop(str(err))
    typer.echo(backups.render_backup(info), nl=False)
    _audit(paths, "backup.made", {"folder": Path(info.folder).name, "files": len(info.files)})


@app.command("restore")
def restore_command(
    source: Annotated[Path, typer.Option("--from", help="The backup folder (its name starts with qa-backup-).")],
    replace: Annotated[
        bool,
        typer.Option("--replace", help="Also when a store is there. The files of now are moved aside, not deleted."),
    ] = False,
    check: Annotated[bool, typer.Option("--check", help="Only check that the backup is whole. Change nothing.")] = False,
) -> None:
    """Put a backup into the tool folder. Nothing is deleted."""
    paths = default_paths()
    try:
        if check:
            info = backups.check_backup(source)
            typer.echo(f"The backup is whole: {info.folder} (made at {info.made_at}, {len(info.files)} file(s)).")
            return
        moved = backups.restore_backup(paths, source, replace)
    except backups.BackupError as err:
        _stop(str(err))
    typer.echo(f"Restored into {paths.home}.")
    for path in moved:
        typer.echo(f"  moved aside: {path.name}")
    try:
        with Store.open(paths.store) as store:
            store.audit("user", "backup.restored", {"from": source.resolve().name, "moved_aside": len(moved)})
    except (StoreError, sqlite3.Error):
        _stop("The restored store cannot be opened.")


@app.command("clean")
def clean_command(
    out_days: Annotated[int, typer.Option("--out-days", min=1, help="Keep raw tool output this many days.")] = backups.OUT_DAYS,
    report_days: Annotated[
        int, typer.Option("--report-days", min=1, help="Keep report files this many days.")
    ] = backups.REPORT_DAYS,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Only say what would be removed.")] = False,
) -> None:
    """Remove old files by the rule. The store is never made smaller."""
    paths = default_paths()
    report = backups.clean_old(paths, out_days, report_days, dry_run=dry_run)
    typer.echo(backups.render_clean(report), nl=False)
    if not dry_run:
        _audit(paths, "clean.done", report.model_dump(exclude={"problems"}))


@model_app.command("check")
def model_check(project: ProjectOption = Path(".")) -> None:
    """Test the local model of this project and measure its speed."""
    client = _llm_client(project, default_paths())
    typer.echo(CHECK_NOTE, err=True)
    try:
        result = run_check(client)
    except LlmError as err:
        _stop(str(err))
    typer.echo(render_check(result), nl=False)
    if not result.ok:
        raise typer.Exit(code=EXIT_FAILED)


def _decide(project: Path, item_id: str, choice: ReviewChoice, reason: str = "") -> None:
    with _project_store(project) as (store, name, _paths):
        try:
            item = review.decide(store, name, item_id, choice, reason)
        except review.ReviewError as err:
            _stop(str(err))
    typer.echo(review.render_item(item), nl=False)


ItemArgument = Annotated[str, typer.Argument(help='The ID of the item, from "qa review list".')]


IdeasOption = Annotated[
    bool,
    typer.Option("--explain", help="Also show the idea of the local model about each finding. It changes nothing."),
]
IDEAS_HEAD = (
    'Ideas about these items. The local model wrote them, except where a line says "by code".\n'
    "They are ideas, not facts. They change no order and no decision."
)


def _labels(
    project: Path, paths: QaPaths, packs: list[tuple[review.ReviewItem, recipes.Answer]]
) -> Iterator[tuple[review.ReviewItem, labels.Label]]:
    """The label for each item. The model is only started when code cannot give the label."""
    client: LlmClient | None = None
    for item, answer in packs:
        label = labels.code_label(answer, item.finding)
        if label is None:
            if client is None:
                client = _llm_client(project, paths)
                typer.echo(WAIT_NOTE, err=True)
            try:
                label = labels.label_finding(client, answer, item.finding)
            except LlmError as err:
                _stop(str(err))
        yield item, label


@review_app.command("list")
def review_list(
    project: ProjectOption = Path("."),
    limit: Annotated[int, typer.Option("--limit", min=1, help="How many items to show.")] = review.DEFAULT_LIMIT,
    explain: IdeasOption = False,
) -> None:
    """Show the findings of the last run that wait for your decision."""
    packs: list[tuple[review.ReviewItem, recipes.Answer]] = []
    with _project_store(project) as (store, name, paths):
        try:
            items = review.build_list(store, name, limit)
            if explain:
                context = _context(store, name, project, paths)
                packs = [(item, labels.evidence_for(context, items.run, item.finding)) for item in items.items]
        except (review.ReviewError, recipes.AskError) as err:
            _stop(str(err))
    # The list is printed first, by the same code as without --explain.
    typer.echo(review.render_list(items), nl=False)
    head_printed = False
    for item, label in _labels(project, paths, packs):
        if not head_printed:
            typer.echo("")
            typer.echo(IDEAS_HEAD)
            head_printed = True
        typer.echo(labels.render_line(item.item_id, label))


@review_app.command("show")
def review_show(item_id: ItemArgument, project: ProjectOption = Path("."), explain: IdeasOption = False) -> None:
    """Show one finding with its history and your decision."""
    packs: list[tuple[review.ReviewItem, recipes.Answer]] = []
    with _project_store(project) as (store, name, paths):
        try:
            item = review.find_item(store, name, item_id)
            if explain:
                run, _items = review.load_items(store, name)
                packs = [(item, labels.evidence_for(_context(store, name, project, paths), run, item.finding))]
        except (review.ReviewError, recipes.AskError) as err:
            _stop(str(err))
    typer.echo(review.render_item(item), nl=False)
    for _item, answer in packs:
        typer.echo("")
        typer.echo(recipes.render_answer(answer, summary_follows=True), nl=False)
    for _item, label in _labels(project, paths, packs):
        typer.echo("")
        typer.echo(labels.render_label(label), nl=False)


@review_app.command("accept")
def review_accept(item_id: ItemArgument, project: ProjectOption = Path(".")) -> None:
    """Yes, this is real. The finding becomes "confirmed by you"."""
    _decide(project, item_id, ReviewChoice.ACCEPT)


@review_app.command("reject")
def review_reject(
    item_id: ItemArgument,
    reason: Annotated[str, typer.Option("--reason", help="One of: " + ", ".join(review.REJECT_REASONS) + ".")],
    project: ProjectOption = Path("."),
) -> None:
    """No, with a reason. The finding stays in the store but leaves the list."""
    _decide(project, item_id, ReviewChoice.REJECT, reason)


@review_app.command("later")
def review_later(item_id: ItemArgument, project: ProjectOption = Path(".")) -> None:
    """Not now. The finding goes to the end of the list."""
    _decide(project, item_id, ReviewChoice.LATER)
