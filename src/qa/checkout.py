"""Make a clean copy of one commit.

The tool never works in your working folder. It exports the TRACKED files
of a commit, so an untracked file such as ".env" never enters the copy.
"""

from __future__ import annotations

import os
import subprocess
import tarfile
from pathlib import Path


class CheckoutError(RuntimeError):
    """The clean copy could not be made. The message is one simple sentence."""


def _git(repo_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run(
            ["git", "-C", str(repo_dir), *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=300, check=False, env=env, stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise CheckoutError("git is not installed.") from exc
    except subprocess.TimeoutExpired as exc:
        raise CheckoutError("git did not answer in time.") from exc


def clean_checkout(repo_dir: Path, commit: str, dest_dir: Path) -> str:
    """Export the tracked files of ``commit`` into the new folder ``dest_dir``.

    Returns the full commit SHA.
    """
    if not commit or commit.startswith("-") or any(ch.isspace() for ch in commit):
        raise CheckoutError(f'"{commit}" is not a valid commit name.')
    if not repo_dir.is_dir():
        raise CheckoutError(f"{repo_dir} is not a folder.")
    if _git(repo_dir, "rev-parse", "--git-dir").returncode != 0:
        raise CheckoutError(f"{repo_dir} is not a git repository.")
    resolved = _git(repo_dir, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}")
    sha = resolved.stdout.strip()
    if resolved.returncode != 0 or len(sha) < 40:
        raise CheckoutError(f'The commit "{commit}" was not found. The repository needs at least one commit.')
    if dest_dir.exists() and any(dest_dir.iterdir()):
        raise CheckoutError(f"{dest_dir} is not empty.")
    dest_dir.mkdir(parents=True, exist_ok=True)

    archive = dest_dir.parent / f"{dest_dir.name}.tar"
    try:
        made = _git(repo_dir, "archive", "--format=tar", f"--output={archive}", sha)
        if made.returncode != 0:
            raise CheckoutError("git could not export the commit.")
        with tarfile.open(archive, "r:") as tar:
            # The "data" filter refuses links and paths that leave the folder.
            tar.extractall(dest_dir, filter="data")
    except (tarfile.TarError, OSError) as exc:
        raise CheckoutError("The files of the commit could not be unpacked.") from exc
    finally:
        archive.unlink(missing_ok=True)
    return sha
