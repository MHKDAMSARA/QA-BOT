from __future__ import annotations

import os
from pathlib import Path

import pytest

from qa import coverage_xml
from qa.coverage_xml import parse_coverage_xml
from qa.models import CoverageFile

FIXTURES = Path(__file__).parent / "fixtures" / "coverage"


def _xml(source: str, classes: str) -> str:
    """A small Cobertura file with one <source> folder."""
    return (
        '<?xml version="1.0" ?>\n'
        '<coverage version="1">\n'
        f"<sources><source>{source}</source></sources>\n"
        f'<packages><package name="."><classes>{classes}</classes></package></packages>\n'
        "</coverage>\n"
    )


def _class(filename: str, lines: dict[int, int]) -> str:
    rows = "".join(f'<line number="{number}" hits="{hits}"/>' for number, hits in lines.items())
    return f'<class name="x" filename="{filename}"><methods/><lines>{rows}</lines></class>'


# --------------------------------------------------------------------------
# Good files
# --------------------------------------------------------------------------


def test_reads_a_real_coverage_py_file(tmp_path: Path) -> None:
    # The fixture was written by coverage.py 7.17 for a small project.
    files = parse_coverage_xml(FIXTURES / "coverage_py.xml", tmp_path)

    assert files == [
        CoverageFile(path="calc.py", lines_valid=7, lines_covered=5),
        CoverageFile(path="tests/test_basic.py", lines_valid=6, lines_covered=6),
    ]


def test_a_line_with_zero_hits_is_valid_but_not_covered(tmp_path: Path) -> None:
    report = tmp_path / "report.xml"
    report.write_text(_xml(str(tmp_path), _class("app.py", {1: 0, 2: 0, 3: 7})))

    assert parse_coverage_xml(report, tmp_path) == [CoverageFile(path="app.py", lines_valid=3, lines_covered=1)]


def test_lines_under_methods_are_not_counted_twice_and_classes_of_one_file_are_merged(tmp_path: Path) -> None:
    files = parse_coverage_xml(FIXTURES / "with_methods.xml", tmp_path)

    # Lines 1, 2, 3 and 9. Line 2 has hits only in the first class, line 3
    # only in the second class. Both are covered.
    assert files == [CoverageFile(path="shop/cart.py", lines_valid=4, lines_covered=3)]


def test_two_spellings_of_one_file_are_merged(tmp_path: Path) -> None:
    report = tmp_path / "report.xml"
    classes = _class("pkg/a.py", {1: 1, 2: 0}) + _class("pkg\\a.py", {1: 0, 2: 0, 3: 4})
    report.write_text(_xml(str(tmp_path), classes))

    # Line 1 has hits in the first entry only, line 3 in the second only.
    assert parse_coverage_xml(report, tmp_path) == [CoverageFile(path="pkg/a.py", lines_valid=3, lines_covered=2)]


def test_backslashes_in_a_file_name_become_forward_slashes(tmp_path: Path) -> None:
    files = parse_coverage_xml(FIXTURES / "backslash_paths.xml", tmp_path)

    assert files == [CoverageFile(path="pkg/sub/mod.py", lines_valid=2, lines_covered=1)]


def test_a_file_with_no_classes_gives_an_empty_list(tmp_path: Path) -> None:
    report = tmp_path / "report.xml"
    report.write_text('<?xml version="1.0" ?><coverage version="1"><packages/></coverage>')

    assert parse_coverage_xml(report, tmp_path) == []


def test_result_is_sorted_by_path(tmp_path: Path) -> None:
    report = tmp_path / "report.xml"
    report.write_text(_xml(str(tmp_path), _class("zeta.py", {1: 1}) + _class("alpha.py", {1: 1})))

    assert [f.path for f in parse_coverage_xml(report, tmp_path)] == ["alpha.py", "zeta.py"]


# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------


def test_file_name_is_relative_to_its_source_folder(tmp_path: Path) -> None:
    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)
    (project / "src" / "mod.py").write_text("x = 1\n")
    report = tmp_path / "report.xml"
    report.write_text(_xml(str(project / "src"), _class("mod.py", {1: 1})))

    assert [f.path for f in parse_coverage_xml(report, project)] == ["src/mod.py"]


def test_with_two_source_folders_the_one_that_has_the_file_wins(tmp_path: Path) -> None:
    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)
    (project / "lib").mkdir()
    (project / "lib" / "mod.py").write_text("x = 1\n")
    report = tmp_path / "report.xml"
    sources = f"{project / 'src'}</source><source>{project / 'lib'}"
    report.write_text(_xml(sources, _class("mod.py", {1: 1})))

    assert [f.path for f in parse_coverage_xml(report, project)] == ["lib/mod.py"]


def test_absolute_file_name_inside_the_project_becomes_relative(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    report = tmp_path / "report.xml"
    report.write_text(_xml("/somewhere/else", _class(str(project / "pkg" / "a.py"), {1: 1})))

    assert [f.path for f in parse_coverage_xml(report, project)] == ["pkg/a.py"]


def test_files_outside_the_project_are_left_out(tmp_path: Path) -> None:
    files = parse_coverage_xml(FIXTURES / "outside_project.xml", tmp_path)

    # "/etc/passwd" and "../other/secret.py" are not project files.
    assert files == [CoverageFile(path="app.py", lines_valid=2, lines_covered=1)]


@pytest.mark.parametrize("name", [".", "pkg/..", "./"])
def test_a_name_that_is_the_project_folder_itself_is_left_out(tmp_path: Path, name: str) -> None:
    report = tmp_path / "report.xml"
    report.write_text(_xml(str(tmp_path), _class(name, {1: 1}) + _class("app.py", {1: 1})))

    assert [f.path for f in parse_coverage_xml(report, tmp_path)] == ["app.py"]


def test_a_source_folder_outside_the_project_cannot_pull_files_in(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    (other / "mod.py").write_text("x = 1\n")
    report = tmp_path / "report.xml"
    report.write_text(_xml(str(other), _class("mod.py", {1: 1})))

    # The file exists only in the other folder. The name is then read as a
    # project path; it never becomes a path that leaves the project.
    assert [f.path for f in parse_coverage_xml(report, project)] == ["mod.py"]


def test_a_link_in_the_project_that_points_outside_is_left_out(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n")
    (project / "link.py").symlink_to(outside)
    report = tmp_path / "report.xml"
    report.write_text(_xml(str(project), _class("link.py", {1: 1}) + _class("real.py", {1: 1})))

    assert [f.path for f in parse_coverage_xml(report, project)] == ["real.py"]


# --------------------------------------------------------------------------
# Files that must be refused
# --------------------------------------------------------------------------


def test_a_file_with_a_doctype_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="DOCTYPE"):
        parse_coverage_xml(FIXTURES / "with_doctype.xml", tmp_path)


def test_a_file_with_entities_is_refused_before_they_are_used(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="DOCTYPE"):
        parse_coverage_xml(FIXTURES / "entity_bomb.xml", tmp_path)


def test_a_doctype_in_another_encoding_is_refused_too(tmp_path: Path) -> None:
    # A search for the bytes "<!DOCTYPE" would not find this one.
    text = '<?xml version="1.0" encoding="utf-16"?><!DOCTYPE coverage [<!ENTITY a "b">]><coverage/>'
    report = tmp_path / "report.xml"
    report.write_bytes(text.encode("utf-16"))

    with pytest.raises(ValueError, match="DOCTYPE"):
        parse_coverage_xml(report, tmp_path)


def test_a_cut_off_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not valid XML"):
        parse_coverage_xml(FIXTURES / "truncated.xml", tmp_path)


def test_an_empty_file_is_refused(tmp_path: Path) -> None:
    report = tmp_path / "report.xml"
    report.write_text("")

    with pytest.raises(ValueError, match="not valid XML"):
        parse_coverage_xml(report, tmp_path)


def test_xml_that_is_not_a_coverage_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not a Cobertura coverage file"):
        parse_coverage_xml(FIXTURES / "not_coverage.xml", tmp_path)


def test_hits_that_are_not_a_number_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="bad hits value"):
        parse_coverage_xml(FIXTURES / "bad_hits.xml", tmp_path)


@pytest.mark.parametrize("number", ["0", "-3", "1.5", "", "1_0", "9" * 40])
def test_a_bad_line_number_is_refused(tmp_path: Path, number: str) -> None:
    report = tmp_path / "report.xml"
    row = f'<class name="x" filename="app.py"><lines><line number="{number}" hits="1"/></lines></class>'
    report.write_text(_xml(str(tmp_path), row))

    with pytest.raises(ValueError, match="bad number"):
        parse_coverage_xml(report, tmp_path)


def test_a_class_without_a_file_name_is_refused(tmp_path: Path) -> None:
    report = tmp_path / "report.xml"
    report.write_text(_xml(str(tmp_path), '<class name="x"><lines/></class>'))

    with pytest.raises(ValueError, match="no file name"):
        parse_coverage_xml(report, tmp_path)


def test_a_file_that_is_too_large_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(coverage_xml, "MAX_COVERAGE_BYTES", 100)  # a small limit, so the fixture can be small

    with pytest.raises(ValueError, match="too large"):
        parse_coverage_xml(FIXTURES / "coverage_py.xml", tmp_path)


def test_a_missing_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="cannot be read"):
        parse_coverage_xml(tmp_path / "nothing.xml", tmp_path)


def test_a_folder_in_place_of_the_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / "report.xml").mkdir()

    with pytest.raises(ValueError, match="not a normal file"):
        parse_coverage_xml(tmp_path / "report.xml", tmp_path)


def test_a_link_in_place_of_the_file_is_refused(tmp_path: Path) -> None:
    # Code in the sandbox could leave a link to another file on the host.
    target = tmp_path / "real.xml"
    target.write_text(_xml(str(tmp_path), _class("app.py", {1: 1})))
    link = tmp_path / "coverage.xml"
    link.symlink_to(target)

    with pytest.raises(ValueError, match="not a normal file"):
        parse_coverage_xml(link, tmp_path)


@pytest.mark.skipif(os.name == "nt", reason="POSIX only: file modes, time zones and pipes work differently on Windows")
def test_a_pipe_in_place_of_the_file_is_refused_without_waiting(tmp_path: Path) -> None:
    # Opening a pipe that nobody writes to would block for ever.
    pipe = tmp_path / "coverage.xml"
    os.mkfifo(pipe)

    with pytest.raises(ValueError, match="not a normal file"):
        parse_coverage_xml(pipe, tmp_path)
