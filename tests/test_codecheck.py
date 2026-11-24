"""Tests for the built-in code audit."""

from __future__ import annotations

from pathlib import Path

from qa.codecheck import audit, check_source, secret_values
from qa.fixes import fix_for
from qa.models import FindingKind, Severity

BAD = '''\
import hashlib, os, pickle, subprocess, tempfile, yaml, requests

API_KEY = "sk_live_9f8e7d6c5b4a3210"
password = "changeme"
TOKEN = ""
DEBUG = True


def run(user_text, data, name):
    eval(user_text)
    os.system("ls " + name)
    subprocess.run(["ls", name], shell=True)
    subprocess.run(["ls", name])
    pickle.loads(data)
    yaml.load(data)
    yaml.load(data, Loader=yaml.SafeLoader)
    requests.get("https://x", verify=False)
    hashlib.md5(data)
    hashlib.sha256(data)
    tempfile.mktemp()
    app.run(debug=True)
'''


def test_the_rules_find_what_they_should_and_not_more() -> None:
    found = sorted((rule, line) for rule, line, _name in check_source(BAD))
    assert found == [
        ("debug", 6), ("debug", 21), ("eval", 10), ("no-verify", 17), ("pickle", 14), ("secret", 3),
        ("shell", 11), ("shell", 12), ("temp-file", 20), ("weak-hash", 18), ("yaml-load", 15),
    ]  # fmt: skip
    # "changeme" and "" are placeholders, a list without shell=True is fine, and so is yaml with a safe loader.
    assert secret_values(BAD) == ["sk_live_9f8e7d6c5b4a3210"]


def test_the_audit_of_a_folder(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "main.py").write_text(BAD, encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("eval('1')\n", encoding="utf-8")  # test files are skipped
    (tmp_path / ".venv" / "lib").mkdir(parents=True)
    (tmp_path / ".venv" / "lib" / "x.py").write_text("eval('1')\n", encoding="utf-8")  # so is a virtual environment
    (tmp_path / "broken.py").write_text("def (:\n", encoding="utf-8")
    findings, notes, secrets = audit(tmp_path)
    assert {finding.path for finding in findings} == {"app/main.py"} and len(findings) == 11
    assert all(finding.kind is FindingKind.SAST and finding.tool == "qa-code" for finding in findings)
    assert all(fix_for(finding) is not None for finding in findings)  # each rule has its fix
    secret = next(finding for finding in findings if finding.rule_id == "code.secret")
    assert secret.snippet is None and "sk_live" not in secret.message and secret.severity is Severity.HIGH
    assert secrets == ["sk_live_9f8e7d6c5b4a3210"]
    assert [note.reason for note in notes] == ["1 Python file(s) could not be read."]
    # The IDs stay the same when lines are added above.
    (tmp_path / "app" / "main.py").write_text("# a new line\n" + BAD, encoding="utf-8")
    assert {f.fingerprint for f in audit(tmp_path)[0]} == {f.fingerprint for f in findings}
