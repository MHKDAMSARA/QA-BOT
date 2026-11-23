from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from qa.config import (
    CONFIG_NAME,
    ConfigError,
    default_config_text,
    load_config,
    write_default_config,
)
from qa.models import ProjectConfig, QaConfig, SandboxConfig, ScannersConfig, TestsConfig


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / CONFIG_NAME
    path.write_text(text, encoding="utf-8")
    return path


def _error(tmp_path: Path) -> str:
    with pytest.raises(ConfigError) as info:
        load_config(tmp_path)
    message = str(info.value)
    assert str(tmp_path / CONFIG_NAME) in message
    assert "Traceback" not in message and "\n" not in message
    return message


def test_load_reads_values_and_keeps_defaults(tmp_path: Path) -> None:
    _write(
        tmp_path,
        '[project]\nname = "shop"\n'
        '[tests]\ncommand = ["pytest", "-q"]\nrerun_failed = 0\n'
        '[scanners]\nenabled = ["gitleaks"]\n'
        '[scanners.commands]\ngitleaks = ["gitleaks", "dir", "{src}"]\n'
        '[sandbox]\nbackend = "none"\ncpus = 1.5\n',
    )
    config = load_config(tmp_path)
    assert config.project.name == "shop"
    assert config.project.language == "python"
    assert config.tests.command == ["pytest", "-q"]
    assert config.tests.rerun_failed == 0
    assert config.tests.timeout_s == 1800
    assert config.scanners.enabled == ["gitleaks"]
    assert config.scanners.commands == {"gitleaks": ["gitleaks", "dir", "{src}"]}
    assert config.sandbox.backend == "none"
    assert config.sandbox.cpus == 1.5


def test_missing_file(tmp_path: Path) -> None:
    assert _error(tmp_path) == f"Config file not found: {tmp_path / CONFIG_NAME}."


def test_broken_toml(tmp_path: Path) -> None:
    _write(tmp_path, "[project\nname = ")
    assert "is not valid TOML" in _error(tmp_path)


def test_not_utf8(tmp_path: Path) -> None:
    (tmp_path / CONFIG_NAME).write_bytes(b'[project]\nname = "\xff\xfe"\n')
    assert "is not UTF-8 text" in _error(tmp_path)


def test_unknown_key_is_named(tmp_path: Path) -> None:
    _write(tmp_path, '[project]\nname = "shop"\n[sandbox]\nnetwork = true\n')
    assert "has an unknown key: sandbox.network." in _error(tmp_path)


def test_unknown_section_is_named(tmp_path: Path) -> None:
    _write(tmp_path, '[project]\nname = "shop"\n[llm]\nmodel = "x"\n')
    assert "has an unknown key: llm." in _error(tmp_path)


def test_missing_required_key(tmp_path: Path) -> None:
    _write(tmp_path, "[tests]\nrerun_failed = 1\n")
    assert "is missing the key: project." in _error(tmp_path)


def test_wrong_type_names_key_and_hides_value(tmp_path: Path) -> None:
    _write(tmp_path, '[project]\nname = "shop"\n[tests]\ntimeout_s = "hunter2-very-long"\n')
    message = _error(tmp_path)
    assert "has a wrong value for the key tests.timeout_s" in message
    assert "hunter2" not in message


def test_wrong_choice(tmp_path: Path) -> None:
    _write(tmp_path, '[project]\nname = "shop"\n[sandbox]\nbackend = "docker"\n')
    assert "has a wrong value for the key sandbox.backend" in _error(tmp_path)


def test_more_problems_are_counted(tmp_path: Path) -> None:
    _write(tmp_path, '[project]\nname = "shop"\nfoo = 1\n[tests]\nbar = 2\n')
    assert "There are 1 more problems in this file." in _error(tmp_path)


def test_template_loads_and_shows_the_real_defaults(tmp_path: Path) -> None:
    _write(tmp_path, default_config_text("shop"))
    assert load_config(tmp_path) == QaConfig(project=ProjectConfig(name="shop"))


def test_template_shows_every_option() -> None:
    text = default_config_text("shop")
    for model in (ProjectConfig, TestsConfig, ScannersConfig, SandboxConfig):
        for field in model.model_fields:
            assert f"{field} = " in text or f"[scanners.{field}]" in text, field


def test_template_escapes_the_project_name() -> None:
    name = 'a"b\\c\n[sandbox]\nbackend = "none"\x7f é'
    data = tomllib.loads(default_config_text(name))
    assert data["project"]["name"] == name
    assert data["sandbox"]["backend"] == "podman"


def test_write_creates_a_file_that_loads(tmp_path: Path) -> None:
    path = write_default_config(tmp_path, "shop")
    assert path == tmp_path / CONFIG_NAME
    assert load_config(tmp_path).project.name == "shop"


def test_write_refuses_to_overwrite(tmp_path: Path) -> None:
    path = _write(tmp_path, "keep me")
    with pytest.raises(ConfigError, match="already exists"):
        write_default_config(tmp_path, "shop")
    assert path.read_text(encoding="utf-8") == "keep me"


def test_write_into_missing_folder(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot be written"):
        write_default_config(tmp_path / "nope", "shop")
