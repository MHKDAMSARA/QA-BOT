from __future__ import annotations

import os
import socket
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import IO

from qa import winjob
from qa.sandbox import _WINDOWS_ENV, DEFAULT_PATH, IS_WINDOWS, _check_argv, _find_program_windows, _kill_group

ENV_PREFIX = 'QA_TEST_'
POLL_S = 0.2
LOG_TAIL_BYTES = 4000


class AppError(Exception):
    pass


def app_env(environ: Mapping[str, str]) -> dict[str, str]:
    env = {'PATH': environ.get('PATH', DEFAULT_PATH)}
    if IS_WINDOWS:
        env.update({name: environ[name] for name in _WINDOWS_ENV if name in environ})
    env.update(
        {name: value for name, value in environ.items() if name.startswith(ENV_PREFIX) and '\0' not in value}
    )
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    return env


class TestApp:
    __test__ = False

    def __init__(
        self, command: Sequence[str], cwd: Path, log_path: Path, environ: Mapping[str, str] | None = None
    ) -> None:
        self._command = list(command)
        self._cwd = cwd
        self._log_path = log_path
        self._env = app_env(environ if environ is not None else os.environ)
        self._proc: subprocess.Popen[bytes] | None = None
        self._job: int | None = None
        self._log: IO[bytes] | None = None

    def __enter__(self) -> TestApp:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def start(self) -> None:
        try:
            args = _check_argv(self._command)
        except Exception:
            raise AppError('The start command of the test copy is empty.') from None
        if IS_WINDOWS:
            program = _find_program_windows(args[0], self._env['PATH'])
            if program is None:
                raise AppError(f'The program "{args[0][:80]}" of the start command was not found.')
            args = [program, *args[1:]]
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log = self._log_path.open('wb')
        except OSError:
            raise AppError('The file for the output of the test copy cannot be written.') from None
        self._job = winjob.new_job() if IS_WINDOWS else None
        try:
            self._proc = subprocess.Popen(
                args,
                cwd=self._cwd,
                env=self._env,
                stdin=subprocess.DEVNULL,
                stdout=self._log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except FileNotFoundError:
            self.stop()
            raise AppError(
                f'The program "{self._command[0][:80]}" of the start command was not found.'
            ) from None
        except OSError:
            self.stop()
            raise AppError('The start command of the test copy could not be started.') from None
        if self._job is not None:
            winjob.add_process(self._job, self._proc.pid)

    @property
    def exit_code(self) -> int | None:
        return None if self._proc is None else self._proc.poll()

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            _kill_group(proc, self._job)
        elif self._job is not None:
            winjob.end_job(self._job)
        self._job = None
        if self._log is not None:
            self._log.close()
            self._log = None

    def wait_until_listening(
        self, address: str, port: int, timeout_s: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        end = clock() + timeout_s
        while True:
            code = self.exit_code
            if code is not None:
                raise AppError(f'The test copy of the app ended by itself, with exit code {code}.')
            try:
                with socket.create_connection((address, port), timeout=1.0):
                    return
            except OSError:
                pass
            if clock() >= end:
                raise AppError(
                    f'The test copy of the app did not accept connections in {timeout_s:g} seconds.'
                )
            time.sleep(POLL_S)
