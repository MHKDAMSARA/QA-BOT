"""Where the tool keeps its own data.

The tool never writes into the project repository (PLAN.md, safety rule 6).
Everything it produces goes under one home directory:

    $QA_HOME            (default: ~/.local/share/qa)
    ├── qa.sqlite       the store
    ├── work/           clean copies of commits, one folder per run
    ├── out/            raw tool output of each run
    ├── reports/        Markdown and HTML reports
    ├── index/          the code index, one file per project (can be made again)
    ├── llm.sqlite      every prompt and answer of the local model (also its cache)
    ├── evals/          your private test sets for the chat, one file per project
    ├── scope/          the scope files: which systems may get requests, one file per project
    └── queue/          "run commit X" notes written by the git hook
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def qa_home() -> Path:
    env = os.environ.get("QA_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".local" / "share" / "qa").resolve()


@dataclass(frozen=True)
class QaPaths:
    home: Path

    @property
    def store(self) -> Path:
        return self.home / "qa.sqlite"

    @property
    def work(self) -> Path:
        return self.home / "work"

    @property
    def out(self) -> Path:
        return self.home / "out"

    @property
    def reports(self) -> Path:
        return self.home / "reports"

    @property
    def queue(self) -> Path:
        return self.home / "queue"

    @property
    def index(self) -> Path:
        return self.home / "index"

    @property
    def llm_log(self) -> Path:
        """Every prompt and answer of the local model. As sensitive as the code."""
        return self.home / "llm.sqlite"

    @property
    def evals(self) -> Path:
        """Your private test sets for the chat, one file per project."""
        return self.home / "evals"

    @property
    def scopes(self) -> Path:
        """The scope files: which systems the tool may send requests to. One file per project."""
        return self.home / "scope"

    def ensure(self) -> "QaPaths":
        """Create the directories. Only the owner may read them (mode 700)."""
        for d in (self.home, self.work, self.out, self.reports, self.queue, self.index, self.evals, self.scopes):
            d.mkdir(parents=True, exist_ok=True)
            try:
                d.chmod(0o700)
            except OSError:
                pass
        return self


def default_paths() -> QaPaths:
    return QaPaths(home=qa_home())
