"""Load qa.toml."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

from pydantic import ValidationError

from qa.models import QaConfig

CONFIG_NAME = "qa.toml"


class ConfigError(RuntimeError):
    """qa.toml is missing or wrong. The message is one simple sentence."""


def load_config(project_dir: Path) -> QaConfig:
    path = project_dir / CONFIG_NAME
    if not path.is_file():
        raise ConfigError(f'There is no {CONFIG_NAME} in {project_dir}. Run "qa init" first.')
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path} could not be read.") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} is not valid TOML: {exc}.") from exc
    try:
        return QaConfig.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first["loc"]) or "the file"
        kind = "is not a known setting" if first["type"] == "extra_forbidden" else first["msg"]
        raise ConfigError(f'{path}: "{where}" {kind}.') from exc


def default_config_text(project_name: str) -> str:
    return f"""# Settings of the local QA tool for this project.

[project]
name = {json.dumps(project_name)}
language = "python"          # the language adapter. Known: python

[tests]
# command = ["python", "-m", "pytest"]   # replaces the default test command
rerun_failed = 2             # a failed test is run again alone this many times
timeout_s = 1800

[scanners]
# A scanner that is not installed is listed in the report under "Not tested".
enabled = ["opengrep", "osv-scanner", "betterleaks"]
timeout_s = 900

# Replace the command of a scanner. {{src}} = project folder, {{out}} = SARIF file.
# [scanners.commands]
# opengrep = ["opengrep", "scan", "--config", "{{src}}/.semgrep", "--sarif", "--output", "{{out}}", "{{src}}"]

[sandbox]
# "podman": rootless container with no network (Linux). Needs "image".
# "none":   commands run on this machine. NOT isolated. Use it only for
#           code you trust. There is no automatic change from podman to none.
backend = "none"
# image = "localhost/qa-python:latest"   # an image with python, pytest and your dependencies
gvisor = "auto"              # "auto", "on" or "off"
memory = "2g"
cpus = 2.0
pids_limit = 512
"""


def write_default_config(project_dir: Path, project_name: str) -> Path:
    path = project_dir / CONFIG_NAME
    if path.exists():
        raise ConfigError(f"{path} already exists. It was not changed.")
    path.write_text(default_config_text(project_name), encoding="utf-8")
    return path
