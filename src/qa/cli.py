"""The "qa" command."""

from __future__ import annotations

from pathlib import Path

import typer

from qa import doctor as doctor_mod
from qa.config import ConfigError, load_config, write_default_config
from qa.paths import default_paths
from qa.pipeline import EXIT_PIPELINE_FAILED, run_pipeline
from qa.report import render_html, render_markdown, render_text_summary
from qa.store import Store, StoreError

app = typer.Typer(add_completion=False, no_args_is_help=True, help="Local QA pipeline. See PLAN.md.")


def _fail(message: str) -> None:
    typer.echo(message, err=True)
    raise typer.Exit(EXIT_PIPELINE_FAILED)


@app.command()
def init(path: Path = typer.Argument(Path("."), help="The project folder.")) -> None:
    """Write a qa.toml template into the project."""
    folder = path.resolve()
    if not folder.is_dir():
        _fail(f"{folder} is not a folder.")
    try:
        written = write_default_config(folder, folder.name)
    except (ConfigError, OSError) as exc:
        _fail(str(exc))
    typer.echo(f"Wrote {written}. Read it, then commit it and run: qa run")


@app.command()
def doctor() -> None:
    """Look at this machine and say what is ON and OFF."""
    typer.echo(doctor_mod.render_text(doctor_mod.collect()))


@app.command()
def run(
    project: Path = typer.Option(Path("."), "--project", help="The project folder (a git repository)."),
    commit: str = typer.Option("HEAD", "--commit", help="The commit to test."),
    trigger: str = typer.Option("manual", "--trigger", help="manual, push or nightly."),
) -> None:
    """Test and scan one commit, and show what is new."""
    if trigger not in ("manual", "push", "nightly"):
        _fail("--trigger must be manual, push or nightly.")
    result = run_pipeline(project, default_paths(), commit=commit, trigger=trigger)
    if result.report is None:
        _fail(result.message or "The run failed.")
    typer.echo(render_text_summary(result.report))
    typer.echo(f"Report: {result.report_md}")
    typer.echo(f"Report: {result.report_html}")
    raise typer.Exit(result.exit_code)


@app.command()
def report(
    project: Path = typer.Option(Path("."), "--project", help="The project folder."),
    run_id: int = typer.Option(0, "--run", help="The run ID. Default: the last run of the project."),
    fmt: str = typer.Option("text", "--format", help="text, md or html."),
) -> None:
    """Show the report of a run again."""
    if fmt not in ("text", "md", "html"):
        _fail("--format must be text, md or html.")
    paths = default_paths()
    if not paths.store.is_file():
        _fail('There is no run yet. Run "qa run" first.')
    try:
        with Store.open(paths.store) as store:
            if run_id <= 0:
                last = store.last_run(load_config(project.resolve()).project.name, finished_only=False)
                if last is None:
                    _fail('There is no run of this project yet. Run "qa run" first.')
                run_id = last.id
            data = store.build_report(run_id)
    except (ConfigError, StoreError) as exc:
        _fail(str(exc))
    except KeyError:
        _fail(f"There is no run {run_id}.")
    render = {"text": render_text_summary, "md": render_markdown, "html": render_html}[fmt]
    typer.echo(render(data))


if __name__ == "__main__":
    app()
