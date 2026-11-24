"""The git hook that asks for a run when you push.

PLAN.md, section 7, Phase 1: "a git hook only writes a note 'run commit X'
into a queue folder ... The hook never runs qa itself, because a hook runs
as you, with your keys."

So the hook is a few lines of shell. It reads the commits that git is
about to push and writes one small note per commit into the queue folder.
It starts no program of the tool, it reads nothing from the tool folder,
and it always ends with "ok", so it can never stop a push.

``qa hook install`` is a command that YOU run, as yourself, once per
project. It is the only place where the tool writes into a repository, and
only into its hooks folder. It never replaces a hook that it did not write.
"""

from __future__ import annotations

import os
from pathlib import Path

from qa.checkout import git_read
from qa.runqueue import NOTE_HEAD, NOTE_SUFFIX, PUSH

HOOK_NAME = "pre-push"
MARKER = "# qa-hook 1"

_SCRIPT = """\
#!/bin/sh
@MARKER@ - written by "qa hook install". Remove it with "qa hook remove".
# It only writes a note into the queue folder of the QA tool. It never
# starts the tool, and it never stops a push.
queue=@QUEUE@
project=@PROJECT@
while read -r local_ref local_sha remote_ref remote_sha; do
    case "$local_sha" in
        ""|*[!0-9a-f]*) continue ;;
    esac
    case "$local_sha" in
        *[!0]*) ;;
        *) continue ;;  # only zeros: a branch is deleted, there is nothing to test
    esac
    name="$queue/$(date +%Y%m%dT%H%M%S)-$$-$local_sha"
    {
        printf '%s\\n' '@HEAD@'
        printf 'project=%s\\n' "$project"
        printf 'commit=%s\\n' "$local_sha"
        printf 'trigger=%s\\n' '@TRIGGER@'
    } > "$name.tmp" 2>/dev/null && mv "$name.tmp" "$name@SUFFIX@" 2>/dev/null
done
exit 0
"""


class HookError(Exception):
    """The hook cannot be installed or removed. The text is one simple sentence."""


def _quote(path: Path) -> str:
    """The path as one word for the shell, inside single quotes."""
    text = path.as_posix()
    if any(ord(ch) < 32 for ch in text):
        raise HookError("A folder name has a character that cannot be written into a hook.")
    return "'" + text.replace("'", "'\\''") + "'"


def hook_script(queue_dir: Path, project_dir: Path) -> str:
    """The text of the hook for this project and this queue folder."""
    return (
        _SCRIPT.replace("@MARKER@", MARKER)
        .replace("@QUEUE@", _quote(queue_dir.resolve()))
        .replace("@PROJECT@", _quote(project_dir.resolve()))
        .replace("@HEAD@", NOTE_HEAD)
        .replace("@TRIGGER@", PUSH)
        .replace("@SUFFIX@", NOTE_SUFFIX)
    )


def hook_file(project_dir: Path) -> Path:
    """Where the hook of this repository belongs."""
    folder = project_dir.resolve()
    if git_read(folder, ["rev-parse", "--git-dir"]) is None:
        raise HookError(f"This folder is not a git repository: {folder}")
    # A shared hooks folder (core.hooksPath) serves other repositories too.
    # The tool does not write there.
    if (git_read(folder, ["config", "--get", "core.hooksPath"]) or "").strip():
        raise HookError(
            'This repository uses its own hooks folder (core.hooksPath). Add the hook there yourself: '
            '"qa hook show" prints it.'
        )
    hooks = (git_read(folder, ["rev-parse", "--git-path", "hooks"]) or "").strip()
    if not hooks:
        raise HookError("git did not say where the hooks of this repository are.")
    path = Path(hooks)
    return (path if path.is_absolute() else folder / path) / HOOK_NAME


def _is_ours(path: Path) -> bool:
    try:
        return MARKER in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def install(project_dir: Path, queue_dir: Path) -> Path:
    """Write the hook. A hook that the tool did not write is never replaced."""
    path = hook_file(project_dir)
    if (path.exists() or path.is_symlink()) and not _is_ours(path):
        raise HookError(
            f'There is already a hook that this tool did not write: {path}. It was not changed. '
            'Add the lines yourself: "qa hook show" prints them.'
        )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(hook_script(queue_dir, project_dir), encoding="utf-8", newline="\n")
        if os.name != "nt":
            path.chmod(0o755)
    except OSError:
        raise HookError(f"The hook cannot be written: {path}") from None
    return path


def remove(project_dir: Path) -> Path | None:
    """Remove the hook, if the tool wrote it. None: there was no hook."""
    path = hook_file(project_dir)
    if not path.exists() and not path.is_symlink():
        return None
    if not _is_ours(path):
        raise HookError(f"This tool did not write the hook {path}. It was not removed.")
    try:
        path.unlink()
    except OSError:
        raise HookError(f"The hook cannot be removed: {path}") from None
    return path
