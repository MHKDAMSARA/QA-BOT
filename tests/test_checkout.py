"""Tests for qa.checkout: a clean copy holds tracked files only."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from qa.checkout import CheckoutError, clean_checkout


def git(repo: Path, *args: str) -> str:
    """Run git in ``repo`` with a fixed test identity. Returns stdout."""
    base = ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
    done = subprocess.run(
        [*base, "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, check=True
    )
    return done.stdout


def make_repo(repo: Path, files: dict[str, str]) -> None:
    """Create a git repository with one commit that holds ``files``."""
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", "--", *files)
    git(repo, "commit", "-q", "-m", "first")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Two commits, plus an untracked .env, an ignored file and an uncommitted change."""
    path = tmp_path / "repo"
    make_repo(path, {"a.txt": "version one\n", "sub/b.txt": "b\n", ".gitignore": "ignored.txt\n"})
    (path / "a.txt").write_text("version two\n", encoding="utf-8")
    git(path, "commit", "-q", "-am", "second")
    (path / ".env").write_text("PASSWORD=do-not-copy\n", encoding="utf-8")
    (path / "ignored.txt").write_text("ignored\n", encoding="utf-8")
    (path / "sub" / "b.txt").write_text("not committed\n", encoding="utf-8")
    return path


def _names(folder: Path) -> list[str]:
    # as_posix(): the same names on Windows, where str() would give "sub\b.txt".
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


def test_copy_holds_tracked_files_only(repo: Path, tmp_path: Path) -> None:
    status_before = git(repo, "status", "--porcelain")
    dest = tmp_path / "copy"

    sha = clean_checkout(repo, "HEAD", dest)

    assert sha == git(repo, "rev-parse", "HEAD").strip()
    assert len(sha) == 40
    # No .env, no ignored file, no .git folder.
    assert _names(dest) == [".gitignore", "a.txt", "sub/b.txt"]
    assert (dest / "a.txt").read_text(encoding="utf-8") == "version two\n"
    # The committed text, not the uncommitted change in the working folder.
    assert (dest / "sub" / "b.txt").read_text(encoding="utf-8") == "b\n"
    assert git(repo, "status", "--porcelain") == status_before


def test_older_commit_gives_older_files(repo: Path, tmp_path: Path) -> None:
    dest = tmp_path / "copy"

    sha = clean_checkout(repo, "HEAD~1", dest)

    assert sha == git(repo, "rev-parse", "HEAD~1").strip()
    assert (dest / "a.txt").read_text(encoding="utf-8") == "version one\n"


def test_existing_empty_folder_is_accepted(repo: Path, tmp_path: Path) -> None:
    dest = tmp_path / "copy"
    dest.mkdir()

    clean_checkout(repo, "HEAD", dest)

    assert (dest / "a.txt").is_file()


@pytest.mark.parametrize("commit", ["--output=/tmp/qa-should-not-exist", "-h", "", "HEAD\n--help"])
def test_commit_that_looks_like_an_option_is_refused(repo: Path, tmp_path: Path, commit: str) -> None:
    with pytest.raises(CheckoutError, match="not valid"):
        clean_checkout(repo, commit, tmp_path / "copy")
    assert not (tmp_path / "copy").exists()


@pytest.mark.parametrize("commit", ["no-such-branch", "HEAD~50", "HEAD:a.txt"])
def test_unknown_commit_is_refused(repo: Path, tmp_path: Path, commit: str) -> None:
    with pytest.raises(CheckoutError, match="not found"):
        clean_checkout(repo, commit, tmp_path / "copy")
    assert not (tmp_path / "copy").exists()


def test_folder_that_is_not_empty_is_refused(repo: Path, tmp_path: Path) -> None:
    dest = tmp_path / "copy"
    dest.mkdir()
    (dest / "old.txt").write_text("old\n", encoding="utf-8")

    with pytest.raises(CheckoutError, match="not empty"):
        clean_checkout(repo, "HEAD", dest)

    assert _names(dest) == ["old.txt"]


def test_folder_inside_the_repository_is_refused(repo: Path) -> None:
    with pytest.raises(CheckoutError, match="inside the project"):
        clean_checkout(repo, "HEAD", repo / "copy")
    assert not (repo / "copy").exists()


def test_folder_without_git_is_refused(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    with pytest.raises(CheckoutError, match="not a git repository"):
        clean_checkout(plain, "HEAD", tmp_path / "copy")


def test_link_that_points_outside_is_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    make_repo(repo, {"a.txt": "a\n"})
    (repo / "leak").symlink_to("/etc/hostname")
    git(repo, "add", "--", "leak")
    git(repo, "commit", "-q", "-m", "link")
    dest = tmp_path / "copy"

    with pytest.raises(CheckoutError, match="cannot be copied safely"):
        clean_checkout(repo, "HEAD", dest)

    # No half-written copy stays behind.
    assert list(dest.iterdir()) == []
