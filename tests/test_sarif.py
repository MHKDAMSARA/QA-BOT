from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from qa import sarif
from qa.fingerprint import code_finding_fingerprint, secret_finding_fingerprint
from qa.models import FindingKind, Severity
from qa.redact import MASK_TEXT
from qa.sarif import normalise_path, parse_sarif

FIXTURES = Path(__file__).parent / "fixtures" / "sarif"
SECRET_1 = "qa-test-secret-value-12345"
SECRET_2 = "second-secret-0987654321"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "app").mkdir(parents=True)
    (root / "app" / "run.py").write_text("def a(data):\n\n    eval(data)\n\ndef b(data):\n\n    eval(data)\n")
    (root / "app" / "db.py").write_text("import db\ncur.execute(\"...\" + name)\n")
    (root / "config.py").write_text(
        f'import os\nAPI_KEY = "{SECRET_1}"\n\n\nTOKEN = "{SECRET_2}"\n'
    )
    return root


def _write_sarif(path: Path, results: list[dict], rules: list[dict] | None = None, **run_extra: object) -> Path:
    run = {"tool": {"driver": {"name": "t", "rules": rules or []}}, "results": results, **run_extra}
    path.write_text(json.dumps({"version": "2.1.0", "runs": [run]}))
    return path


def _result(uri: str, rule: str = "r1", line: int | None = 1, message: str = "m", **extra: object) -> dict:
    physical: dict = {"artifactLocation": {"uri": uri}}
    if line is not None:
        physical["region"] = {"startLine": line}
    return {"ruleId": rule, "message": {"text": message}, "locations": [{"physicalLocation": physical}], **extra}


# ---- paths -----------------------------------------------------------------


def test_path_relative_and_file_uri_and_absolute(project: Path) -> None:
    assert normalise_path("./app/../app/run.py", project) == "app/run.py"
    assert normalise_path("app\\run.py", project) == "app/run.py"
    assert normalise_path(f"{project.as_uri()}/app/my%20file.py", project) == "app/my file.py"
    assert normalise_path(f"{project}/app/run.py", project) == "app/run.py"


def test_drive_letter_paths_as_text(tmp_path: Path) -> None:
    # Pure text handling of Windows paths. It runs on every system.
    to_path = sarif._uri_to_path
    assert to_path("file:///C:/Work/proj/a%20b.py") == "C:/Work/proj/a b.py"  # the correct form
    assert to_path("file://C:/Work/proj/a.py") == "C:/Work/proj/a.py"  # two slashes: also seen
    assert to_path("C:\\Work\\proj\\a.py") == "C:/Work/proj/a.py"
    assert to_path("file:///etc/passwd") == "/etc/passwd"
    assert sarif._inside("c:/work/PROJ/app/run.py", "C:/Work/proj") == "app/run.py"  # Windows ignores letter case
    assert sarif._inside("C:/Work/proj", "C:/Work/proj/") == ""
    assert sarif._inside("C:/Work/proj-other/x.py", "C:/Work/proj") is None
    assert sarif._inside("/work/PROJ/x.py", "/work/proj") is None  # Linux does not ignore it
    # A path on another drive is never inside the project.
    assert normalise_path("Q:\\other\\..\\x.py", tmp_path) == "Q:/x.py"


@pytest.mark.skipif(os.name != "nt", reason="needs a real Windows project folder")
def test_windows_project_paths(project: Path) -> None:
    root = project.as_posix()
    assert normalise_path(f"{project}\\app\\run.py", project) == "app/run.py"
    assert normalise_path(f"file://{root}/app/run.py", project) == "app/run.py"
    assert normalise_path(f"{root.swapcase()}/app/run.py", project) == "app/run.py"
    assert normalise_path(f"{root}/app/../../x.py", project) == f"{project.parent.as_posix()}/x.py"


def test_path_with_uri_base_id(project: Path, tmp_path: Path) -> None:
    out = _write_sarif(
        tmp_path / "base.sarif",
        [{"ruleId": "r", "message": {"text": "m"}, "locations": [{"physicalLocation": {
            "artifactLocation": {"uri": "app/run.py", "uriBaseId": "SRCROOT"}}}]}],
        originalUriBaseIds={"SRCROOT": {"uri": f"{project.as_uri()}/"}},
    )
    assert parse_sarif(out, project, "t", FindingKind.SAST).findings[0].path == "app/run.py"


def test_path_outside_project_never_escapes(project: Path) -> None:
    assert normalise_path("../../etc/passwd", project) == "etc/passwd"
    assert normalise_path("file:///etc/../etc/passwd", project) == "/etc/passwd"
    # A sibling folder with the same prefix is NOT inside the project.
    # (The result always has forward slashes, also on Windows.)
    assert normalise_path(f"{project}-other/x.py", project) == f"{project.as_posix()}-other/x.py"
    assert normalise_path(f"{project}/../secret.txt", project) == f"{project.parent.as_posix()}/secret.txt"


def test_file_outside_project_is_not_read(project: Path, tmp_path: Path) -> None:
    (tmp_path / "outside.txt").write_text("outside-line-content\n")
    (project / "link.txt").symlink_to(tmp_path / "outside.txt")
    out = _write_sarif(tmp_path / "o.sarif", [_result("link.txt"), _result("../outside.txt")])
    for finding in parse_sarif(out, project, "t", FindingKind.SAST).findings:
        assert finding.snippet is None


# ---- severity --------------------------------------------------------------


@pytest.mark.parametrize(
    ("score", "level", "expected"),
    [
        ("9.0", "note", Severity.CRITICAL),
        ("7.0", "note", Severity.HIGH),
        ("4.0", "note", Severity.MEDIUM),
        ("0.1", "error", Severity.LOW),
        ("0", "error", Severity.HIGH),  # 0 is no score: the level decides
        ("not a number", "warning", Severity.MEDIUM),
        (None, "error", Severity.HIGH),
        (None, "note", Severity.LOW),
        (None, "strange", Severity.UNKNOWN),
    ],
)
def test_severity_mapping(project: Path, tmp_path: Path, score: str | None, level: str, expected: Severity) -> None:
    extra: dict = {"level": level}
    if score is not None:
        extra["properties"] = {"security-severity": score}
    out = _write_sarif(tmp_path / "s.sarif", [_result("app/run.py", **extra)])
    assert parse_sarif(out, project, "t", FindingKind.SAST).findings[0].severity is expected


# ---- tool shapes -----------------------------------------------------------


def test_semgrep_shape_and_occurrence_numbers(project: Path) -> None:
    findings = parse_sarif(FIXTURES / "semgrep.sarif", project, "semgrep", FindingKind.SAST).findings
    by_path = {(f.path, f.line): f for f in findings}
    assert len(findings) == 4

    first, second = by_path[("app/run.py", 3)], by_path[("app/run.py", 7)]
    rule = "python.lang.security.audit.eval-detected"
    # Line 7 comes first in the SARIF file, but line 3 is the first in the source file.
    assert first.fingerprint == code_finding_fingerprint("semgrep", rule, "app/run.py", "eval(data)", 0)
    assert second.fingerprint == code_finding_fingerprint("semgrep", rule, "app/run.py", "eval(data)", 1)
    assert first.severity is Severity.HIGH  # level "error" from the rule
    assert first.snippet == "eval(data)"

    sqli = by_path[("app/db.py", 2)]
    assert sqli.severity is Severity.CRITICAL  # security-severity 9.1 from the rule
    assert sqli.kind is FindingKind.SAST and sqli.tool == "semgrep"

    # The file does not exist: the snippet of the SARIF file is the context.
    missing = by_path[("gone/missing.py", 40)]
    assert missing.snippet == "f = open(name)"
    assert missing.severity is Severity.LOW


def test_fingerprint_stays_when_lines_move(project: Path) -> None:
    before = parse_sarif(FIXTURES / "semgrep.sarif", project, "semgrep", FindingKind.SAST).findings
    # Same flagged text, other line numbers in the report.
    doc = json.loads((FIXTURES / "semgrep.sarif").read_text())
    moved = project.parent / "moved.sarif"
    (project / "app" / "db.py").write_text("import db\n\n\ncur.execute(\"...\" + name)\n")
    for result in doc["runs"][0]["results"]:
        if result["ruleId"].endswith("sqli"):
            result["locations"][0]["physicalLocation"]["region"]["startLine"] = 4
    moved.write_text(json.dumps(doc))
    after = parse_sarif(moved, project, "semgrep", FindingKind.SAST).findings
    assert {f.fingerprint for f in before} == {f.fingerprint for f in after}


def test_osv_shape_uses_package_and_version(project: Path, tmp_path: Path) -> None:
    # as_uri() gives "file:///tmp/proj" on Linux and "file:///C:/tmp/proj" on Windows.
    text = (FIXTURES / "osv.sarif").read_text().replace("file:///PROJECT", project.as_uri())
    out = tmp_path / "osv.sarif"
    out.write_text(text)
    findings = parse_sarif(out, project, "osv-scanner", FindingKind.DEPENDENCY).findings
    by_rule = {f.rule_id: f for f in findings}
    cve = by_rule["CVE-2022-24713"]
    assert cve.path == "Cargo.lock" and cve.line is None and cve.snippet is None
    assert cve.severity is Severity.HIGH  # 7.5 wins over level "warning"
    assert by_rule["GHSA-0000-1111-2222"].severity is Severity.MEDIUM
    assert cve.fingerprint == code_finding_fingerprint("osv-scanner", "CVE-2022-24713", "Cargo.lock", "regex@1.5.1", 0)


def test_long_message_is_cut(project: Path, tmp_path: Path) -> None:
    out = _write_sarif(tmp_path / "l.sarif", [_result("app/run.py", message="x" * 2000)])
    assert len(parse_sarif(out, project, "t", FindingKind.SAST).findings[0].message) == 500


# ---- secrets ---------------------------------------------------------------


def test_gitleaks_secret_is_in_no_finding_field(project: Path) -> None:
    parsed = parse_sarif(FIXTURES / "gitleaks.sarif", project, "gitleaks", FindingKind.SECRET)
    # One secret comes from the snippet, the other only from the project file (columns).
    assert SECRET_1 in parsed.secret_strings
    assert SECRET_2 in parsed.secret_strings
    assert [f.line for f in parsed.findings] == [2, 5]
    for index, finding in enumerate(parsed.findings):
        assert finding.snippet is None
        assert finding.kind is FindingKind.SECRET
        assert finding.fingerprint == secret_finding_fingerprint("gitleaks", "generic-api-key", "config.py", index)
        dumped = finding.model_dump_json()
        assert SECRET_1 not in dumped and SECRET_2 not in dumped
    assert SECRET_1 not in repr(parsed) and SECRET_2 not in repr(parsed)


def test_betterleaks_message_is_masked(project: Path) -> None:
    parsed = parse_sarif(FIXTURES / "betterleaks.sarif", project, "betterleaks", FindingKind.SECRET)
    finding = parsed.findings[0]
    assert finding.path == "config.py"
    assert SECRET_1 not in finding.message
    assert MASK_TEXT in finding.message
    assert finding.snippet is None
    assert parsed.secret_strings == [SECRET_1]


def test_known_secret_is_masked_in_sast_finding(project: Path, tmp_path: Path) -> None:
    out = _write_sarif(tmp_path / "k.sarif", [_result("config.py", line=2, message=f"hardcoded {SECRET_1}")])
    plain = parse_sarif(out, project, "t", FindingKind.SAST).findings[0]
    assert SECRET_1 in (plain.snippet or "")  # without the mask the line is kept as it is
    masked = parse_sarif(out, project, "t", FindingKind.SAST, known_secrets=[SECRET_1]).findings[0]
    assert SECRET_1 not in masked.model_dump_json()
    assert MASK_TEXT in (masked.snippet or "") and MASK_TEXT in masked.message


# ---- broken input ----------------------------------------------------------


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", '{"version": "2.1.0"}', '{"runs": "x"}'])
def test_broken_file_raises_value_error(project: Path, tmp_path: Path, content: str) -> None:
    bad = tmp_path / "bad.sarif"
    bad.write_text(content)
    with pytest.raises(ValueError, match="SARIF"):
        parse_sarif(bad, project, "t", FindingKind.SAST)


def test_missing_file_raises_value_error(project: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="cannot be read"):
        parse_sarif(tmp_path / "nope.sarif", project, "t", FindingKind.SAST)


def test_too_big_file_is_refused(project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = _write_sarif(tmp_path / "big.sarif", [_result("app/run.py")])
    monkeypatch.setattr(sarif, "MAX_SARIF_BYTES", 10)
    with pytest.raises(ValueError, match="50 MB"):
        parse_sarif(out, project, "t", FindingKind.SAST)


def test_wrong_types_inside_do_not_crash(project: Path, tmp_path: Path) -> None:
    out = tmp_path / "w.sarif"
    out.write_text(json.dumps({"runs": [{"tool": 5, "results": [
        "text", {"ruleId": 7, "message": [], "locations": [{"physicalLocation": {"region": {"startLine": "9"}}}]},
    ]}, None]}))
    findings = parse_sarif(out, project, "t", FindingKind.SAST).findings
    assert len(findings) == 1
    assert findings[0].rule_id == "unknown-rule" and findings[0].line is None and findings[0].path == ""
