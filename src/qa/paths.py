from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def qa_home() -> Path:
    env = os.environ.get('QA_HOME')
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / '.local' / 'share' / 'qa').resolve()


@dataclass(frozen=True)
class QaPaths:
    home: Path

    @property
    def store(self) -> Path:
        return self.home / 'qa.sqlite'

    @property
    def work(self) -> Path:
        return self.home / 'work'

    @property
    def out(self) -> Path:
        return self.home / 'out'

    @property
    def reports(self) -> Path:
        return self.home / 'reports'

    @property
    def queue(self) -> Path:
        return self.home / 'queue'

    @property
    def index(self) -> Path:
        return self.home / 'index'

    @property
    def llm_log(self) -> Path:
        return self.home / 'llm.sqlite'

    @property
    def evals(self) -> Path:
        return self.home / 'evals'

    @property
    def scopes(self) -> Path:
        return self.home / 'scope'

    def ensure(self) -> 'QaPaths':
        for d in (
            self.home,
            self.work,
            self.out,
            self.reports,
            self.queue,
            self.index,
            self.evals,
            self.scopes,
        ):
            d.mkdir(parents=True, exist_ok=True)
            try:
                d.chmod(0o700)
            except OSError:
                pass
        return self


def default_paths() -> QaPaths:
    return QaPaths(home=qa_home())
