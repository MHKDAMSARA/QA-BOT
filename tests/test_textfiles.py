"""Files that you write by hand are read also when a Windows editor put a byte order mark in front."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from qa import textfiles
from qa.apitest import load_examples
from qa.config import load_config
from qa.evalset import load_set
from qa.openapi import load_contract
from qa.paths import QaPaths
from qa.runqueue import registered, registry_file
from qa.scope import load_scope

BOM = b"\xef\xbb\xbf"


def _with_mark(path: Path, text: str) -> Path:
    path.write_bytes(BOM + text.encode("utf-8"))
    return path


def test_a_byte_order_mark_is_not_a_broken_file(tmp_path: Path) -> None:
    assert load_config(_with_mark(tmp_path / "qa.toml", '[project]\nname = "shop"\n').parent).project.name == "shop"

    scope = load_scope(_with_mark(tmp_path / "scope.toml", 'environment = "test"\n[[target]]\nbase_url = "http://127.0.0.1"\n'))
    assert scope.target[0].host == "127.0.0.1"

    assert load_set(_with_mark(tmp_path / "eval.toml", "pass_mark = 0.8\n")).pass_mark == 0.8

    examples = load_examples(_with_mark(tmp_path / "ex.toml", '[[example]]\nname = "x"\npath = "/a"\nexpect_status = 200\n'))
    assert examples[0].path == "/a"

    contract = {"openapi": "3.0.3", "paths": {"/a": {"get": {"responses": {}}}}}
    assert len(load_contract(_with_mark(tmp_path / "openapi.json", json.dumps(contract))).operations) == 1

    paths = QaPaths(home=tmp_path / "home").ensure()
    _with_mark(registry_file(paths), '{"version": 1, "projects": ["/code/shop"]}')
    assert registered(paths) == [Path("/code/shop")]


def test_the_readers_keep_their_errors(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        textfiles.load_toml(tmp_path / "none.toml")
    (tmp_path / "bad.toml").write_bytes(b'name = "\xff\xfe"\n')
    with pytest.raises(UnicodeDecodeError):
        textfiles.load_toml(tmp_path / "bad.toml")
    assert textfiles.read_text(_with_mark(tmp_path / "a.txt", "é plain")) == "é plain"
    assert textfiles.load_json(_with_mark(tmp_path / "a.json", "[1]")) == [1]
    # A mark in the middle of a file is not hidden: it stays what it is.
    (tmp_path / "mid.toml").write_bytes(b'a = 1\n' + BOM + b'b = 2\n')
    with pytest.raises(Exception, match="."):
        textfiles.load_toml(tmp_path / "mid.toml")
