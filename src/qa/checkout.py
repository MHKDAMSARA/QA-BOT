from __future__ import annotations

import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

GIT_TIMEOUT_S = 120

_SHA = re.compile(r'[0-9a-f]{40}([0-9a-f]{24})?')


class CheckoutError(Exception):
    pass


def _git_env() -> dict[str, str]:
    env = {name: os.environ[name] for name in ('PATH', 'HOME', 'XDG_CONFIG_HOME') if name in os.environ}
    env.update({'LC_ALL': 'C', 'GIT_TERMINAL_PROMPT': '0', 'GIT_OPTIONAL_LOCKS': '0'})
    return env


def _git(repo_dir: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ['git', '-C', str(repo_dir), *args],
            env=_git_env(),
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            check=False,
        )
    except FileNotFoundError:
        raise CheckoutError('git was not found. Install git, then run again.') from None
    except subprocess.TimeoutExpired:
        raise CheckoutError('git did not answer in time.') from None


def _check_commit_text(commit: str) -> None:
    if not commit or commit.startswith('-') or any(ch in commit for ch in '\0\n\r'):
        raise CheckoutError('The commit name is not valid.')


def _check_repository(repo_dir: Path) -> None:
    if not repo_dir.is_dir():
        raise CheckoutError(f'The project folder does not exist: {repo_dir}')
    done = _git(repo_dir, ['rev-parse', '--git-dir'])
    if done.returncode == 0:
        return
    if 'dubious ownership' in done.stderr:
        raise CheckoutError(
            f'git does not trust this folder because another user owns it: {repo_dir}. '
            'Add it to safe.directory in the git settings of the tool user.'
        )
    raise CheckoutError(f'This folder is not a git repository: {repo_dir}')


def _resolve_commit(repo_dir: Path, commit: str) -> str:
    done = _git(repo_dir, ['rev-parse', '--verify', '--quiet', f'{commit}^{{commit}}'])
    sha = done.stdout.strip()
    if done.returncode != 0 or _SHA.fullmatch(sha) is None:
        raise CheckoutError('The commit was not found in the repository.')
    return sha


def _prepare_dest(repo_dir: Path, dest_dir: Path) -> None:
    if dest_dir.is_symlink():
        raise CheckoutError(f'The target folder must not be a link: {dest_dir}')
    if dest_dir.resolve().is_relative_to(repo_dir):
        raise CheckoutError('The target folder must not be inside the project folder.')
    try:
        if not dest_dir.exists():
            dest_dir.mkdir(parents=True, mode=0o700)
        elif not dest_dir.is_dir() or any(dest_dir.iterdir()):
            raise CheckoutError(f'The target folder exists and is not empty: {dest_dir}')
    except OSError:
        raise CheckoutError(f'The target folder cannot be used: {dest_dir}') from None


def _clear(folder: Path) -> None:
    for child in folder.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


def _export(repo_dir: Path, sha: str, dest_dir: Path) -> None:
    command = ['git', '-C', str(repo_dir), 'archive', '--format=tar', sha]
    try:
        proc = subprocess.Popen(command, env=_git_env(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        raise CheckoutError('git was not found. Install git, then run again.') from None
    assert proc.stdout is not None
    problem = ''
    try:
        with tarfile.open(fileobj=proc.stdout, mode='r|') as tar:
            tar.extractall(dest_dir, filter='data')
    except tarfile.FilterError:
        problem = 'The commit holds a file or a link that cannot be copied safely.'
    except (tarfile.TarError, OSError):
        problem = 'The files of the commit could not be copied.'
    finally:
        if problem:
            proc.kill()
        proc.stdout.close()
        exit_code = proc.wait()
    if not problem and exit_code != 0:
        problem = 'git could not export the commit.'
    if problem:
        _clear(dest_dir)
        raise CheckoutError(problem)


def clean_checkout(repo_dir: Path, commit: str, dest_dir: Path) -> str:
    _check_commit_text(commit)
    repo_dir = repo_dir.resolve()
    _check_repository(repo_dir)
    sha = _resolve_commit(repo_dir, commit)
    _prepare_dest(repo_dir, dest_dir)
    _export(repo_dir, sha, dest_dir)
    return sha


def commit_id(repo_dir: Path, commit: str) -> str:
    _check_commit_text(commit)
    repo_dir = repo_dir.resolve()
    _check_repository(repo_dir)
    return _resolve_commit(repo_dir, commit)


def is_commit_id(text: str) -> bool:
    return _SHA.fullmatch(text) is not None


def git_read(repo_dir: Path, args: list[str]) -> str | None:
    try:
        done = subprocess.run(
            ['git', '-C', str(repo_dir), *args],
            env=_git_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding='utf-8',
            errors='replace',
            timeout=GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None
