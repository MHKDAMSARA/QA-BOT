"""Load and create the project config file (qa.toml).

Every error is a ConfigError with one simple sentence. The sentence names
the file and the problem. It never shows a value from the file.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from qa.models import QaConfig
from qa.textfiles import load_toml

CONFIG_NAME = "qa.toml"


class ConfigError(Exception):
    """The config file is missing, broken, or cannot be written."""


def load_config(project_dir: Path) -> QaConfig:
    """Read qa.toml from the project folder and check it."""
    path = project_dir / CONFIG_NAME
    data = _read_toml(path)
    try:
        return QaConfig.model_validate(data)
    except ValidationError as err:
        raise ConfigError(_validation_sentence(path, err)) from None


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        return load_toml(path)
    except FileNotFoundError:
        raise ConfigError(f"Config file not found: {path}.") from None
    except OSError:
        raise ConfigError(f"Config file cannot be read: {path}.") from None
    except UnicodeDecodeError:
        raise ConfigError(f"Config file {path} is not UTF-8 text.") from None
    except tomllib.TOMLDecodeError as err:
        raise ConfigError(f"Config file {path} is not valid TOML: {err}.") from None


def _validation_sentence(path: Path, err: ValidationError) -> str:
    """Turn the first problem into one sentence. The bad value is not shown."""
    problems = err.errors(include_input=False, include_url=False, include_context=False)
    first = problems[0]
    key = ".".join(str(part) for part in first["loc"]) or "(top level)"
    kind = first["type"]
    if kind == "extra_forbidden":
        text = f"Config file {path} has an unknown key: {key}."
    elif kind == "missing":
        text = f"Config file {path} is missing the key: {key}."
    else:
        text = f"Config file {path} has a wrong value for the key {key}: {first['msg']}."
    more = len(problems) - 1
    if more > 0:
        text += f" There are {more} more problems in this file."
    return text


def _toml_string(value: str) -> str:
    """Write a text as a TOML basic string, with all special characters escaped."""
    parts: list[str] = []
    for char in value:
        if char in ('"', "\\"):
            parts.append("\\" + char)
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            parts.append(f"\\u{ord(char):04X}")
        else:
            parts.append(char)
    return '"' + "".join(parts) + '"'


_TEMPLATE = """\
# qa.toml - settings of the QA tool for this project.
# Every option is shown with its default value.
# A line that starts with "#" is a comment. Unknown keys are refused.

[project]
# Name of the project. It is shown in reports.
name = @NAME@
# Language adapter that runs the tests.
language = "python"

[tests]
# Replace the default test command of the adapter. Default: not set.
# command = ["python", "-m", "pytest"]
# How many more times a failed test is run alone.
rerun_failed = 2
# Time limit for the test run, in seconds.
timeout_s = 1800

[scanners]
# Scanners that run on every run.
enabled = ["opengrep", "osv-scanner", "betterleaks"]
# Time limit for one scanner, in seconds.
timeout_s = 900

# Replace the default command of a scanner. Default: empty.
# {src} is the source folder. {out} is the output file.
[scanners.commands]
# opengrep = ["opengrep", "scan", "--sarif-output", "{out}", "{src}"]

[sandbox]
# "podman": tests and scanners run in a rootless container with no network.
# "none": they run directly on this computer. This is not isolated.
# The tool never changes from "podman" to "none" by itself.
backend = "podman"
# Container image that already holds the test tools. Default: not set.
# image = "localhost/qa-python:1"
# gVisor runtime: "auto" (use it if it is found), "on" or "off".
gvisor = "auto"
# Limits for the container.
memory = "2g"
cpus = 2.0
pids_limit = 512

[llm]
# The local model. It is only used by "qa ask ... --explain", "qa ask auto"
# and "qa model check". With enabled = false no model is asked anything.
enabled = false
# The kind of model server. Only "ollama" is known in this version.
backend = "ollama"
# The model server. It must run on this computer: another address is refused.
base_url = "http://127.0.0.1:11434"
# Name of the model in the server, for example "qwen2.5-coder:7b". Default: not set.
model = ""
# The window (in tokens) that the server must use. A prompt that does not
# fit is refused. It is never sent in a cut form.
# It must be at least prompt_tokens + max_output_tokens + 700.
context_tokens = 4096
# How much evidence (in tokens) the model gets with one question. Less is faster.
prompt_tokens = 1500
# The longest answer of the model, in tokens.
max_output_tokens = 250
# Time limit for one answer, in seconds.
timeout_s = 900

[notify]
# A push message to your phone when a queued or nightly run ends (ntfy).
# It says only "QA run finished: N new item(s)". It names no project, no
# file and no finding. Write the address of your topic here, for example
# "https://ntfy.sh/a-long-secret-name". An access token is read from the
# environment variable QA_NTFY_TOKEN. Default: not set, nothing is sent.
ntfy_url = ""

[api]
# API tests against a TEST copy of your app. Never against production.
# Where the requests may go is not written here: it is in the scope file
# ("qa scope init" makes it). The scope file is yours and is not read from a commit.
enabled = false
# The API contract in the commit (OpenAPI 3, as JSON). Default: not set.
# contract = "openapi.json"
# Your examples in the commit: a request and the answer that you expect. Default: not set.
# examples = "api-examples.toml"
# The command that starts the test copy of your app. It runs in the clean copy
# of the commit. Default: not set, the test system is already running.
# start = ["python", "-m", "myapp", "--port", "8000"]
# The tool waits until this path gives an answer.
ready_path = "/"
# How long the tool waits for the start, in seconds.
start_timeout_s = 60
# Time limit for one request, in seconds.
request_timeout_s = 10.0
# An answer that is slower than this (in seconds) is a finding.
slow_s = 2.0
# A failing request is sent again this many times. It is "reproduced" only
# when it fails every time.
replay = 3
# Headers that go with every request. A value can come from the environment,
# but only from a name that starts with QA_TEST_. Default: none.
# headers = { X-Api-Key = "${QA_TEST_API_KEY}" }

[code]
# The built-in code audit for Python: eval, commands through the shell, pickle,
# verify=False, passwords written in the code, weak hashes, debug mode. It needs
# no extra program. A found password is never shown or kept.
enabled = false

[mutation]
# The mutation step: it makes one small change to your code (for example "<"
# becomes "<="), runs the tests, and looks if a test notices. A change that
# no test notices is a gap in your tests. No model is used.
# Each change is run like your tests. Without the container sandbox, use this
# only for code whose tests touch nothing outside their own folder.
enabled = false
# It is slow. With true it only runs in a run that the nightly timer started.
nightly_only = true
# The time limit of the step in one run, in minutes.
minutes = 20
# How many changes are tried in one run at most.
max_mutants = 50
# Only files whose path starts with one of these. Default: every file that the tests run.
paths = []

[web]
# The website check: it walks the pages of your OWN site (a test copy), follows
# the links that stay on the site, and reports pages with an error, slow pages,
# missing safety headers and weak cookies. It only reads pages (GET).
# Where the site is comes from the scope file ("qa scope init").
enabled = false
# The pages where the walk starts.
pages = ["/"]
# How many pages are asked at most.
max_pages = 30
# The command that starts the test copy of the site. Default: not set, it is already running.
# start = ["python", "-m", "mysite", "--port", "8000"]
# How long the tool waits for the start, in seconds.
start_timeout_s = 60
# Time limit for one page, in seconds.
request_timeout_s = 10.0
# A page that is slower than this (in seconds) is a finding.
slow_s = 3.0
# Open the pages in a headless browser (Edge, Chrome or Chromium on this machine):
# pages that scripts build, pictures as proof, phone and tablet sizes.
browser = true
# How many pages the browser opens.
browser_pages = 5
# The screen sizes for the pictures: "desktop", "tablet", "phone".
devices = ["desktop", "phone"]
# Words or phrases that some page must show, for example ["Contact", "Prices"].
expect = []
# Ask for files that must never be public (.env, .git/config).
private_files = true
"""


def default_config_text(project_name: str) -> str:
    """Return a commented qa.toml that shows every option with its default."""
    return _TEMPLATE.replace("@NAME@", _toml_string(project_name))


def write_default_config(project_dir: Path, project_name: str) -> Path:
    """Create qa.toml. An existing file is never changed."""
    path = project_dir / CONFIG_NAME
    try:
        # Mode "x" fails if the file exists, also if it is a broken link.
        with path.open("x", encoding="utf-8") as handle:
            handle.write(default_config_text(project_name))
    except FileExistsError:
        raise ConfigError(f"Config file already exists: {path}. It was not changed.") from None
    except OSError:
        raise ConfigError(f"Config file cannot be written: {path}.") from None
    return path
