from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any


def read_text(path: Path) -> str:
    return path.read_bytes().decode('utf-8-sig')


def load_toml(path: Path) -> dict[str, Any]:
    return tomllib.loads(read_text(path))


def load_json(path: Path) -> Any:
    return json.loads(read_text(path))
