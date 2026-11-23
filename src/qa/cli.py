"""The "qa" command: init, doctor, run, report.

An expected problem (no config file, not a git repository, sandbox not
available) gives one simple sentence and exit code 2, never a traceback.
"""

from __future__ import annotations

import sqlite3
from enum import StrEnum
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from qa.config import ConfigError, load_config, write_default_config
from qa.doctor import collect, render_text
from qa.models import RunReport
from qa.paths import default_paths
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
