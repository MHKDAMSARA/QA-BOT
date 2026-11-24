"""Read the files that you write by hand (TOML and JSON).

Some Windows editors and PowerShell put three hidden bytes at the start
of a UTF-8 file (a "byte order mark"). The file looks the same in the
editor, but a strict reader calls it broken. These readers accept it.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any


def read_text(path: Path) -> str:
    """The text of a UTF-8 file, without a byte order mark.

    Raises FileNotFoundError, OSError or UnicodeDecodeError.
    """
    return path.read_bytes().decode("utf-8-sig")


def load_toml(path: Path) -> dict[str, Any]:
    """Raises FileNotFoundError, OSError, UnicodeDecodeError or tomllib.TOMLDecodeError."""
    return tomllib.loads(read_text(path))


def load_json(path: Path) -> Any:
    """Raises FileNotFoundError, OSError, UnicodeDecodeError or ValueError."""
    return json.loads(read_text(path))
