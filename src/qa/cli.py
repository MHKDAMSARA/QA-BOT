"""The "qa" command: init, doctor, run, report, ask, review.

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

from qa import recipes, review
from qa.config import ConfigError, load_config, write_default_config
from qa.doctor import collect, render_text
from qa.index import index_file
from qa.models import FindingKind, ReviewChoice, RunReport, Severity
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
app.add_typer(ask_app, name="ask")
app.add_typer(review_app, name="review")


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


def _ask(project: Path, recipe: Callable[[recipes.Context], recipes.Answer]) -> None:
    with _project_store(project) as (store, name, paths):
        context = recipes.Context(
            store=store,
            project=name,
            project_dir=project.resolve(),
            index_path=index_file(paths.index, name),
        )
        try:
            answer = recipe(context)
        except recipes.AskError as err:
            _stop(str(err))
    typer.echo(recipes.render_answer(answer), nl=False)


@ask_app.command("summary")
def ask_summary(project: ProjectOption = Path("."), run_id: RunOption = None) -> None:
    """What happened in a run?"""
    _ask(project, lambda context: recipes.summary(context, run_id))


@ask_app.command("why-failed")
def ask_why_failed(
    test: Annotated[str, typer.Argument(help="The ID of the test, or a part of it.")],
    project: ProjectOption = Path("."),
    run_id: RunOption = None,
) -> None:
    """Why did a test fail?"""
    _ask(project, lambda context: recipes.why_failed(context, test, run_id))


@ask_app.command("changed")
def ask_changed(project: ProjectOption = Path("."), run_id: RunOption = None) -> None:
    """What changed since the last green run?"""
    _ask(project, lambda context: recipes.changed(context, run_id))


@ask_app.command("flaky")
def ask_flaky(
    project: ProjectOption = Path("."),
    runs: Annotated[int, typer.Option("--runs", min=1, help="How many of the last runs to look at.")] = 20,
) -> None:
    """Which tests are flaky?"""
    _ask(project, lambda context: recipes.flaky(context, runs))


@ask_app.command("coverage-gaps")
def ask_coverage_gaps(
    project: ProjectOption = Path("."),
    path: Annotated[str, typer.Option("--path", help="Only files whose path starts with this.")] = "",
    top: Annotated[int, typer.Option("--top", min=1, help="How many files to show.")] = 10,
    run_id: RunOption = None,
) -> None:
    """Where are the coverage gaps?"""
    _ask(project, lambda context: recipes.coverage_gaps(context, path, top, run_id))


@ask_app.command("findings")
def ask_findings(
    project: ProjectOption = Path("."),
    severity: Annotated[Severity | None, typer.Option("--severity", help="Only this severity.")] = None,
    kind: Annotated[FindingKind | None, typer.Option("--kind", help="Only this kind of finding.")] = None,
    include_decided: Annotated[bool, typer.Option("--all", help="Also findings that you accepted or rejected.")] = False,
    top: Annotated[int, typer.Option("--top", min=1, help="How many findings to show.")] = 15,
    run_id: RunOption = None,
) -> None:
    """Which findings are open?"""
    _ask(project, lambda context: recipes.findings(context, severity, kind, include_decided, top, run_id))


@ask_app.command("slowest")
def ask_slowest(
    project: ProjectOption = Path("."),
    top: Annotated[int, typer.Option("--top", min=1, help="How many tests to show.")] = 10,
    run_id: RunOption = None,
) -> None:
    """Which tests are the slowest?"""
    _ask(project, lambda context: recipes.slowest(context, top, run_id))


@ask_app.command("not-tested")
def ask_not_tested(project: ProjectOption = Path("."), run_id: RunOption = None) -> None:
    """What was not tested, and why?"""
    _ask(project, lambda context: recipes.not_tested(context, run_id))


@ask_app.command("code")
def ask_code(
    words: Annotated[list[str], typer.Argument(help="Words or a function name to look for.")],
    project: ProjectOption = Path("."),
    top: Annotated[int, typer.Option("--top", min=1, help="How many pieces of code to show.")] = 6,
) -> None:
    """Where is this in the code? (keyword search in the code index)"""
    _ask(project, lambda context: recipes.code(context, " ".join(words), top))


def _decide(project: Path, item_id: str, choice: ReviewChoice, reason: str = "") -> None:
    with _project_store(project) as (store, name, _paths):
        try:
            item = review.decide(store, name, item_id, choice, reason)
        except review.ReviewError as err:
            _stop(str(err))
    typer.echo(review.render_item(item), nl=False)


ItemArgument = Annotated[str, typer.Argument(help='The ID of the item, from "qa review list".')]


@review_app.command("list")
def review_list(
    project: ProjectOption = Path("."),
    limit: Annotated[int, typer.Option("--limit", min=1, help="How many items to show.")] = review.DEFAULT_LIMIT,
) -> None:
    """Show the findings of the last run that wait for your decision."""
    with _project_store(project) as (store, name, _paths):
        try:
            items = review.build_list(store, name, limit)
        except review.ReviewError as err:
            _stop(str(err))
    typer.echo(review.render_list(items), nl=False)


@review_app.command("show")
def review_show(item_id: ItemArgument, project: ProjectOption = Path(".")) -> None:
    """Show one finding with its history and your decision."""
    with _project_store(project) as (store, name, _paths):
        try:
            item = review.find_item(store, name, item_id)
        except review.ReviewError as err:
            _stop(str(err))
    typer.echo(review.render_item(item), nl=False)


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
