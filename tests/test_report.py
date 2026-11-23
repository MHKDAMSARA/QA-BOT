"""Tests for qa.report: content, wording rules, escaping and file modes."""

from __future__ import annotations

import os
import re
import stat
from html.parser import HTMLParser
from pathlib import Path

from qa.models import (
    FindingKind,
    NotTested,
    ProofLevel,
    RunCounts,
    RunInfo,
    RunReport,
    RunStatus,
    SandboxLevel,
    Severity,
    StoredFinding,
)
from qa.report import (
    BASIC_WALL,
    NOT_ISOLATED,
    NOTHING_SKIPPED,
    render_html,
    render_markdown,
    render_text_summary,
    write_reports,
)

SECTIONS = ["New in this run", "Known from earlier runs", "No longer seen", "Not tested, and why"]

EVIL_HTML = (
    "<script>alert(1)</script><img src=x onerror=alert(2)>"
    "<a href=\"javascript:alert(3)\">x</a></details></code>' onmouseover='x"
)
EVIL_MD = "``` `` ` [evil](http://evil) ![evil](http://evil/i.png) <b>evil</b> | evil\n# evil\n| evil | evil |"


def make_run(level: SandboxLevel = SandboxLevel.GVISOR, **changes: object) -> RunInfo:
    values: dict[str, object] = {
        "id": 7,
        "project": "demo",
        "commit_sha": "0123456789abcdef0123456789abcdef01234567",
        "started_at": "2026-11-23T10:00:00Z",
        "status": RunStatus.FINISHED,
        "sandbox_level": level,
        "sandbox_note": "podman rootless, no network",
        "tool_version": "0.1.0",
    }
    values.update(changes)
    return RunInfo.model_validate(values)


def make_finding(
    kind: FindingKind = FindingKind.SAST,
    proof: ProofLevel = ProofLevel.TOOL_REPORTED,
    **changes: object,
) -> StoredFinding:
    values: dict[str, object] = {
        "fingerprint": "f" * 16,
        "kind": kind,
        "tool": "opengrep",
        "rule_id": "python.sql.injection",
        "severity": Severity.HIGH,
        "path": "src/app.py",
        "line": 12,
        "message": "query is built from user input",
        "proof_level": proof,
    }
    values.update(changes)
    return StoredFinding.model_validate(values)


def full_report() -> RunReport:
    counts = RunCounts(
        tests_total=101, tests_passed=83, tests_failed=5, tests_error=2, tests_skipped=4,
        tests_flaky=7, lines_valid=300, lines_covered=200,
        findings_total=13, findings_new=11, findings_known=17, findings_resolved=19,
    )
    return RunReport(
        run=make_run(),
        counts=counts,
        new_findings=[
            make_finding(FindingKind.DEPENDENCY, tool="osv-scanner", rule_id="GHSA-xxxx", message="old lib"),
            make_finding(FindingKind.SAST),
            make_finding(FindingKind.DEPENDENCY, tool="osv-scanner", rule_id="GHSA-yyyy", message="older lib"),
        ],
        known_findings=[make_finding(rule_id="known.rule")],
        resolved_findings=[make_finding(rule_id="gone.rule")],
        not_tested=[NotTested(area="secret scan", reason="The scanner is not installed.")],
    )


def empty_report(**run_changes: object) -> RunReport:
    return RunReport(run=make_run(**run_changes), counts=RunCounts())


def strip_code_spans(text: str) -> str:
    """Remove Markdown code spans the way CommonMark reads them, line by line."""
    kept: list[str] = []
    for line in text.split("\n"):
        out, pos = "", 0
        runs = list(re.finditer(r"`+", line))
        index = 0
        while index < len(runs):
            opener = runs[index]
            closer = next(
                (r for r in runs[index + 1 :] if len(r.group()) == len(opener.group())), None
            )
            if closer is None:
                index += 1
                continue
            out += line[pos : opener.start()]
            pos = closer.end()
            index = runs.index(closer) + 1
        kept.append(out + line[pos:])
    return "\n".join(kept)


class TagCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str | None]] = []
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag)
        self.attrs.extend(attrs)

    def handle_data(self, data: str) -> None:
        self.text.append(data)


def parse_html(page: str) -> TagCollector:
    collector = TagCollector()
    collector.feed(page)
    collector.close()
    return collector


# ---------------------------------------------------------------- content


def test_full_report_has_all_sections_in_order() -> None:
    report = full_report()
    for text in (render_markdown(report), render_html(report)):
        positions = [text.index(name) for name in ["demo", "0123456", "2026-11-23T10:00:00Z",
                                                   "podman rootless, no network", "Tests total", *SECTIONS]]
        assert positions == sorted(positions)
        assert "01234567" not in text  # only the short commit
        for value in ("python.sql.injection", "GHSA-xxxx", "known.rule", "gone.rule",
                      "secret scan", "The scanner is not installed.", "reported by a tool"):
            assert value in text
        assert NOTHING_SKIPPED not in text


def test_new_findings_are_grouped_by_kind_in_given_order() -> None:
    md = render_markdown(full_report())
    order = [md.index(s) for s in ("Dependency findings", "GHSA-xxxx", "GHSA-yyyy",
                                   "Code scan findings", "python.sql.injection")]
    assert order == sorted(order)
    assert md.count("### Dependency findings") == 1


def test_empty_report_still_has_every_section() -> None:
    report = empty_report()
    for text in (render_markdown(report), render_html(report)):
        for name in SECTIONS:
            assert name in text
        assert NOTHING_SKIPPED in text
        assert "not measured" in text
    assert NOTHING_SKIPPED in render_text_summary(report)


def test_counts_are_exactly_the_run_counts() -> None:
    report = full_report()
    md = render_markdown(report)
    expected = {
        "Tests total": "101", "Tests passed": "83", "Tests failed": "5", "Tests error": "2",
        "Tests skipped": "4", "Tests flaky": "7", "Findings new": "11",
        "Findings known": "17", "Findings resolved": "19",
        "Coverage": "66.6% (200 of 300 lines)",
    }
    for name, value in expected.items():
        assert f"| {name} | {value} |" in md
    page = render_html(report)
    for name, value in expected.items():
        assert f"<tr><td>{name}</td><td>{value}</td></tr>" in page
    summary = render_text_summary(report)
    assert "101 total, 83 passed, 5 failed, 2 error, 4 skipped, 7 flaky" in summary
    assert "11 new, 17 known, 19 resolved" in summary


def test_coverage_not_measured_when_no_valid_lines() -> None:
    report = empty_report()
    report.counts.lines_covered = 5  # no valid lines: a percent would be a lie
    assert "| Coverage | not measured |" in render_markdown(report)
    assert "Coverage: not measured" in render_text_summary(report)
    assert "%" not in render_markdown(report)


def test_sandbox_warning_lines() -> None:
    for level, wanted, unwanted in (
        (SandboxLevel.NONE, NOT_ISOLATED, BASIC_WALL),
        (SandboxLevel.BASIC, BASIC_WALL, NOT_ISOLATED),
    ):
        report = empty_report(sandbox_level=level)
        for text in (render_markdown(report), render_html(report), render_text_summary(report)):
            assert wanted in text
            assert unwanted not in text
    strong = render_markdown(empty_report(sandbox_level=SandboxLevel.GVISOR))
    assert NOT_ISOLATED not in strong and BASIC_WALL not in strong


def test_known_list_is_folded_in_html() -> None:
    page = render_html(full_report())
    start, end = page.index("<details>"), page.index("</details>")
    assert "known.rule" in page[start:end]
    assert "python.sql.injection" not in page[start:end]
    assert "<details>" not in render_html(empty_report())


# ---------------------------------------------------------------- wording


def test_word_bug_only_for_reproduced_or_confirmed() -> None:
    weak = RunReport(
        run=make_run(),
        counts=RunCounts(),
        new_findings=[
            make_finding(FindingKind.SAST, ProofLevel.TOOL_REPORTED),
            make_finding(FindingKind.DEPENDENCY, ProofLevel.IDEA),
            make_finding(FindingKind.TEST_FAILURE, ProofLevel.TOOL_REPORTED),
            make_finding(FindingKind.TEST_FAILURE, ProofLevel.REPRODUCED),
            make_finding(FindingKind.SECRET, ProofLevel.TOOL_REPORTED, snippet=None),
        ],
        not_tested=[NotTested(area="x", reason="y")],
    )
    for text in (render_markdown(weak), render_html(weak), render_text_summary(weak)):
        assert not re.search(r"\bbugs?\b", text, re.IGNORECASE)
        assert "vulnerab" not in text.lower()
    md = render_markdown(weak)
    assert "Finding (reported by a tool)" in md
    assert "Idea (idea only)" in md
    assert "Reproduced failure (reproduced)" in md

    strong = RunReport(
        run=make_run(),
        counts=RunCounts(),
        new_findings=[
            make_finding(FindingKind.SAST, ProofLevel.REPRODUCED),
            make_finding(FindingKind.TEST_FAILURE, ProofLevel.CONFIRMED),
        ],
    )
    md = render_markdown(strong)
    assert "Bug (reproduced)" in md
    assert "Bug (confirmed by you)" in md


def test_secret_shows_only_file_line_and_rule() -> None:
    secret = make_finding(
        FindingKind.SECRET, tool="betterleaks", rule_id="aws-access-key", path="conf/prod.env",
        line=3, message="found key AKIAIOSFODNN7EXAMPLE", snippet=None,
    )
    # The model says snippet is None for secrets. Force one in to prove it is not printed.
    secret.snippet = "aws_key = AKIAIOSFODNN7EXAMPLE"
    other = make_finding(snippet="SNIPPET-TEXT-OF-CODE")
    report = RunReport(run=make_run(), counts=RunCounts(), new_findings=[secret],
                       known_findings=[secret, other], resolved_findings=[secret])
    for text in (render_markdown(report), render_html(report), render_text_summary(report)):
        assert "AKIA" not in text
        assert "aws_key" not in text
        assert "SNIPPET-TEXT-OF-CODE" not in text
    md = render_markdown(report)
    assert "aws-access-key" in md and "conf/prod.env" in md and "line 3" in md


# ---------------------------------------------------------------- escaping


def evil_report(evil: str) -> RunReport:
    finding = make_finding(message=evil, path=evil, rule_id=evil, tool=evil)
    test = make_finding(FindingKind.TEST_FAILURE, rule_id=evil, message=evil, path="")
    return RunReport(
        run=make_run(project=evil, sandbox_note=evil, started_at=evil, tool_version=evil),
        counts=RunCounts(),
        new_findings=[finding, test],
        known_findings=[finding],
        resolved_findings=[finding],
        not_tested=[NotTested(area=evil, reason=evil)],
    )


def test_html_injection_stays_text() -> None:
    page = render_html(evil_report(EVIL_HTML))
    parsed = parse_html(page)
    allowed = {"html", "head", "meta", "title", "style", "body", "h1", "h2", "h3", "p", "table",
               "tr", "th", "td", "ul", "li", "code", "details", "summary", "footer"}
    assert set(parsed.tags) <= allowed
    attr_names = {name for name, _ in parsed.attrs}
    assert attr_names <= {"lang", "charset", "http-equiv", "content", "name", "class"}
    assert parsed.tags.count("details") == 1
    assert page.count("</details>") == 1
    assert "<script" not in page and "<img" not in page and "<a " not in page
    # The evil text is still there, as plain text.
    assert "<script>alert(1)</script>" in "".join(parsed.text)


def test_html_has_csp_viewport_and_no_outside_resources() -> None:
    page = render_html(full_report())
    parsed = parse_html(page)
    metas = dict(parsed.attrs)
    assert ("content", "default-src 'none'; style-src 'unsafe-inline'") in parsed.attrs
    assert metas.get("http-equiv") == "Content-Security-Policy"
    assert ("name", "viewport") in parsed.attrs
    assert "max-width" in page
    for word in ("http://", "https://", "url(", "@import", "<link", "<script"):
        assert word not in page


def test_markdown_injection_stays_inside_code_spans() -> None:
    md = render_markdown(evil_report(EVIL_MD))
    outside = strip_code_spans(md)
    assert "evil" not in outside
    for mark in ("[", "]", "<", "http", "`"):
        assert mark not in outside
    table_lines = [line for line in outside.split("\n") if "|" in line]
    assert len(table_lines) == 12  # header, rule, 10 number rows
    assert all(line.count("|") == 3 for line in table_lines)
    headings = [line for line in md.split("\n") if line.startswith("#")]
    assert len(headings) == 7  # title, 4 sections, 2 kind groups
    # The newline in the evil text did not start a new line: every line starts with fixed text.
    starts = ("# QA report", "## ", "### ", "- ", "| ", "Run 7", "Sandbox: ", "New items",
              "Items ", "Every number")
    assert all(line.startswith(starts) for line in md.split("\n") if line)


def test_backtick_edges_cannot_close_the_span() -> None:
    for evil in ("`", "x`", "`x", "````", "a ` b `` c"):
        md = render_markdown(RunReport(
            run=make_run(), counts=RunCounts(),
            not_tested=[NotTested(area="AREA", reason=evil + " [evil](http://evil)")],
        ))
        assert "evil" not in strip_code_spans(md)


def test_long_values_are_cut_and_control_chars_removed() -> None:
    report = RunReport(
        run=make_run(project="pro\x1b[31mject‮"), counts=RunCounts(),
        new_findings=[make_finding(message="A" * 600 + "TAIL")],
    )
    for text in (render_markdown(report), render_html(report)):
        assert "A" * 500 in text
        assert "A" * 501 not in text
        assert "TAIL" not in text
        assert "(cut)" in text
    for text in (render_markdown(report), render_html(report), render_text_summary(report)):
        assert "\x1b" not in text and "‮" not in text
    assert "(cut)" not in render_markdown(full_report())


# ---------------------------------------------------------------- files


def _assert_private(path: Path) -> None:
    """Only the owner may read the file (mode 600).

    Windows has no such mode: there the access list of the folder
    protects the file, so there is nothing to check here.
    """
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_write_reports_creates_four_private_files(tmp_path: Path) -> None:
    reports_dir = tmp_path / "reports"
    report = full_report()
    md_path, html_path = write_reports(report, reports_dir)
    assert md_path == reports_dir / "run-7.md"
    assert html_path == reports_dir / "run-7.html"
    names = sorted(p.name for p in reports_dir.iterdir())
    assert names == ["latest.html", "latest.md", "run-7.html", "run-7.md"]  # no temp files left
    for path in reports_dir.iterdir():
        _assert_private(path)
    assert md_path.read_text(encoding="utf-8") == render_markdown(report)
    assert (reports_dir / "latest.md").read_text(encoding="utf-8") == render_markdown(report)
    assert (reports_dir / "latest.html").read_text(encoding="utf-8") == render_html(report)


def test_write_reports_replaces_old_latest_and_does_not_follow_symlink(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me", encoding="utf-8")
    (tmp_path / "latest.md").symlink_to(outside)
    (tmp_path / "latest.html").write_text("old", encoding="utf-8")
    (tmp_path / "latest.html").chmod(0o644)
    write_reports(empty_report(), tmp_path)
    assert outside.read_text(encoding="utf-8") == "keep me"
    assert not (tmp_path / "latest.md").is_symlink()
    _assert_private(tmp_path / "latest.html")
    assert "QA report" in (tmp_path / "latest.html").read_text(encoding="utf-8")
