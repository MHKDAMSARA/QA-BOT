"""Turn a RunReport into Markdown, HTML and a short terminal summary.

Rules (PLAN.md, section 4 rule 4 and section 9):

* No database access here. Every number comes from the RunReport.
* Text from findings, tests and "not tested" entries is UNTRUSTED. It is
  wrapped in ``Data``. Each renderer has ONE place that prints ``Data``, so
  the escaping cannot be forgotten.
* The word "bug" is used only for proof level reproduced or confirmed.
* A secret finding shows only file, line and rule. Never a snippet.
"""

from __future__ import annotations

import html
import os
import re
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from qa.models import (
    FindingKind,
    ProofLevel,
    RunCounts,
    RunInfo,
    RunReport,
    SandboxLevel,
    Severity,
    StoredFinding,
)

MAX_VALUE_CHARS = 500
CUT_MARK = " (cut)"
EMPTY_MARK = "(empty)"

NOTHING_SKIPPED = "Everything that was planned for this run was run."
NOT_ISOLATED = "Warning: the commands ran on this machine. They were not isolated."
BASIC_WALL = (
    "Note: a plain container shares the kernel with the host. It is not a strong wall."
)
FOOTER = (
    "Every number in this report comes from the stored results of this run. "
    "Text from tools and tests is shown as it was reported. It is not checked."
)

CSP = "default-src 'none'; style-src 'unsafe-inline'"

CSS = (
    "body{font-family:system-ui,sans-serif;line-height:1.5;max-width:50rem;"
    "margin:0 auto;padding:1rem;color:#222;background:#fff}"
    "code{overflow-wrap:anywhere;white-space:pre-wrap;background:#f2f2f2;padding:0 .2em}"
    "table{border-collapse:collapse}"
    "td,th{border:1px solid #bbb;padding:.2em .6em;text-align:left}"
    "li{margin:.3em 0}"
    ".warn{border-left:.3em solid #b00;padding-left:.6em}"
    "footer{margin-top:2em;font-size:.9em;color:#555}"
)

PROOF_WORDS: dict[ProofLevel, str] = {
    ProofLevel.IDEA: "idea only",
    ProofLevel.TOOL_REPORTED: "reported by a tool",
    ProofLevel.REPRODUCED: "reproduced",
    ProofLevel.CONFIRMED: "confirmed by you",
}

KIND_TITLES: dict[FindingKind, str] = {
    FindingKind.TEST_FAILURE: "Test failures",
    FindingKind.FLAKY_TEST: "Flaky tests",
    FindingKind.SAST: "Code scan findings",
    FindingKind.DEPENDENCY: "Dependency findings",
    FindingKind.SECRET: "Secret findings",
    FindingKind.API: "API findings",
    FindingKind.MUTANT: "Gaps in the tests",
    FindingKind.WEB: "Website findings",
}


# --------------------------------------------------------------------------
# A small document model. Both renderers read it.
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Data:
    """Untrusted text. A renderer must escape it."""

    text: str


Part = str | Data  # a plain str is fixed text written in this file
Line = list[Part]


@dataclass(frozen=True)
class Heading:
    level: int
    line: Line


@dataclass(frozen=True)
class Para:
    line: Line
    warn: bool = False


@dataclass(frozen=True)
class Table:
    rows: list[tuple[str, str]]  # fixed text and numbers only


@dataclass(frozen=True)
class Items:
    lines: list[Line]
    folded: bool = False  # HTML only: put the list inside <details>


@dataclass(frozen=True)
class Footer:
    line: Line


Block = Heading | Para | Table | Items | Footer


# --------------------------------------------------------------------------
# Cleaning untrusted text
# --------------------------------------------------------------------------


def _clean(value: str) -> tuple[str, bool]:
    """Make one safe line: no control characters, no line breaks, cut if long.

    Control characters are removed because they can move the cursor or change
    colours in a terminal, and line breaks can start a new Markdown block.
    """
    chars = [" " if _is_unsafe_char(ch) else ch for ch in value]
    text = " ".join("".join(chars).split())
    if len(text) > MAX_VALUE_CHARS:
        return text[:MAX_VALUE_CHARS], True
    return text, False


def _is_unsafe_char(ch: str) -> bool:
    category = unicodedata.category(ch)
    return category.startswith("C") or category in ("Zl", "Zp")


# --------------------------------------------------------------------------
# Wording
# --------------------------------------------------------------------------


def _item_name(finding: StoredFinding) -> str:
    """The noun for one item. "bug" only from proof level reproduced upward."""
    if finding.kind == FindingKind.MUTANT:
        # A change that no test notices is a gap in the tests. It is never called a bug of the product.
        return "gap in the tests"
    if finding.proof_level == ProofLevel.CONFIRMED:
        return "bug"
    if finding.proof_level == ProofLevel.REPRODUCED:
        if finding.kind == FindingKind.TEST_FAILURE:
            return "reproduced failure"
        if finding.kind == FindingKind.FLAKY_TEST:
            return "flaky test"
        return "bug"
    if finding.proof_level == ProofLevel.IDEA:
        return "idea"
    if finding.kind == FindingKind.TEST_FAILURE:
        return "test failure"
    if finding.kind == FindingKind.FLAKY_TEST:
        return "flaky test"
    return "finding"


# The review list and "qa ask" use the same words, so the rule
# ("bug" only with proof) is written in one place only.
item_name = _item_name


def _finding_line(finding: StoredFinding) -> Line:
    name = _item_name(finding)
    line: Line = [f"{name[0].upper()}{name[1:]} ({PROOF_WORDS[finding.proof_level]})"]
    if finding.severity != Severity.UNKNOWN:
        line.append(f", severity {finding.severity.value}")
    line += [": ", Data(finding.rule_id)]
    if finding.path:
        line += [" in ", Data(finding.path)]
        if finding.line is not None:
            line.append(f" line {finding.line}")
    line += [", tool ", Data(finding.tool), "."]
    # A secret shows only file, line and rule. The message of a secret scanner
    # can hold a part of the secret, so it is not printed. Snippets of scanners are never printed.
    if finding.kind != FindingKind.SECRET and finding.message:
        line += [" Message: ", Data(finding.message)]
    # The evidence of an API finding is the request and the answer. The tool
    # wrote it itself, with test values shown by name only, so it is printed.
    if finding.kind in (FindingKind.API, FindingKind.WEB) and finding.snippet:
        line += [" Evidence: ", Data(evidence_line(finding.snippet))]
    # A gap in the tests shows the line of your code where the change was made.
    if finding.kind == FindingKind.MUTANT and finding.snippet:
        line += [" Code: ", Data(evidence_line(finding.snippet))]
    return line


def evidence_line(snippet: str) -> str:
    """The evidence of an API finding as one line."""
    return " | ".join(part.strip() for part in snippet.splitlines() if part.strip())


def _coverage_text(counts: RunCounts) -> str:
    if counts.lines_valid <= 0:
        return "not measured"
    # Round down, so the report never shows more coverage than there is.
    tenths = counts.lines_covered * 1000 // counts.lines_valid
    return (
        f"{tenths // 10}.{tenths % 10}% "
        f"({counts.lines_covered} of {counts.lines_valid} lines)"
    )


def _sandbox_parts(run: RunInfo) -> tuple[Line, str | None]:
    note: Part = Data(run.sandbox_note) if run.sandbox_note else run.sandbox_level.value
    warning: str | None = None
    if run.sandbox_level == SandboxLevel.NONE:
        warning = NOT_ISOLATED
    elif run.sandbox_level == SandboxLevel.BASIC:
        warning = BASIC_WALL
    return ["Sandbox: ", note], warning


# --------------------------------------------------------------------------
# Building the document
# --------------------------------------------------------------------------


def _count_rows(counts: RunCounts) -> list[tuple[str, str]]:
    return [
        ("Tests total", str(counts.tests_total)),
        ("Tests passed", str(counts.tests_passed)),
        ("Tests failed", str(counts.tests_failed)),
        ("Tests error", str(counts.tests_error)),
        ("Tests skipped", str(counts.tests_skipped)),
        ("Tests flaky", str(counts.tests_flaky)),
        ("Coverage", _coverage_text(counts)),
        ("Findings new", str(counts.findings_new)),
        ("Findings known", str(counts.findings_known)),
        ("Findings resolved", str(counts.findings_resolved)),
    ]


def _group_by_kind(findings: list[StoredFinding]) -> dict[FindingKind, list[StoredFinding]]:
    """Group by kind. Kinds and items keep the order in which they were given."""
    groups: dict[FindingKind, list[StoredFinding]] = {}
    for finding in findings:
        groups.setdefault(finding.kind, []).append(finding)
    return groups


def _head_blocks(report: RunReport) -> list[Block]:
    run = report.run
    sandbox_line, warning = _sandbox_parts(run)
    blocks: list[Block] = [
        Heading(1, ["QA report: ", Data(run.project), " at ", Data(run.commit_sha[:7])]),
        Para([f"Run {run.id}. Started: ", Data(run.started_at), f". Status: {run.status.value}."]),
        Para(sandbox_line),
    ]
    if warning is not None:
        blocks.append(Para([warning], warn=True))
    blocks.append(Table(_count_rows(report.counts)))
    return blocks


def _new_blocks(report: RunReport) -> list[Block]:
    blocks: list[Block] = [Heading(2, ["New in this run"])]
    blocks.append(Para([f"New items: {report.counts.findings_new}."]))
    for kind, findings in _group_by_kind(report.new_findings).items():
        blocks.append(Heading(3, [KIND_TITLES[kind]]))
        blocks.append(Items([_finding_line(f) for f in findings]))
    return blocks


def _old_blocks(report: RunReport) -> list[Block]:
    blocks: list[Block] = [
        Heading(2, ["Known from earlier runs"]),
        Para([f"Items seen before and seen again: {report.counts.findings_known}."]),
    ]
    if report.known_findings:
        blocks.append(Items([_finding_line(f) for f in report.known_findings], folded=True))
    blocks.append(Heading(2, ["No longer seen"]))
    blocks.append(
        Para([f"Items from the run before that were not seen now: {report.counts.findings_resolved}."])
    )
    if report.resolved_findings:
        blocks.append(Items([_finding_line(f) for f in report.resolved_findings]))
    return blocks


def _tail_blocks(report: RunReport) -> list[Block]:
    blocks: list[Block] = [Heading(2, ["Not tested, and why"])]
    if report.not_tested:
        blocks.append(Items([[Data(n.area), ": ", Data(n.reason)] for n in report.not_tested]))
    else:
        blocks.append(Para([NOTHING_SKIPPED]))
    version: Line = [" Made by qa ", Data(report.run.tool_version), "."] if report.run.tool_version else []
    blocks.append(Footer([FOOTER, *version]))
    return blocks


def _build(report: RunReport) -> list[Block]:
    return [
        *_head_blocks(report),
        *_new_blocks(report),
        *_old_blocks(report),
        *_tail_blocks(report),
    ]


# --------------------------------------------------------------------------
# Markdown
# --------------------------------------------------------------------------


def _md_data(value: str) -> str:
    """Put untrusted text in a code span that the text cannot close.

    The fence is one backtick longer than the longest run of backticks in the
    text. Inside a code span Markdown reads nothing: no link, image or HTML.
    Untrusted text is never put in a table, so a pipe cannot add a cell.
    """
    text, was_cut = _clean(value)
    if not text:
        return EMPTY_MARK
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}{CUT_MARK if was_cut else ''}"


def _md_line(line: Line) -> str:
    return "".join(_md_data(p.text) if isinstance(p, Data) else p for p in line)


def _md_block(block: Block) -> str:
    if isinstance(block, Heading):
        return f"{'#' * block.level} {_md_line(block.line)}"
    if isinstance(block, Table):
        rows = [f"| {name} | {value} |" for name, value in block.rows]
        return "\n".join(["| What | Number |", "| --- | --- |", *rows])
    if isinstance(block, Items):
        return "\n".join(f"- {_md_line(line)}" for line in block.lines)
    return _md_line(block.line)


def render_markdown(report: RunReport) -> str:
    return "\n\n".join(_md_block(block) for block in _build(report)) + "\n"


# --------------------------------------------------------------------------
# HTML
# --------------------------------------------------------------------------


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def _html_data(value: str) -> str:
    text, was_cut = _clean(value)
    if not text:
        return _esc(EMPTY_MARK)
    return f"<code>{_esc(text)}</code>{_esc(CUT_MARK) if was_cut else ''}"


def _html_line(line: Line) -> str:
    return "".join(_html_data(p.text) if isinstance(p, Data) else _esc(p) for p in line)


def _html_items(block: Items) -> str:
    rows = "".join(f"<li>{_html_line(line)}</li>\n" for line in block.lines)
    listing = f"<ul>\n{rows}</ul>"
    if block.folded:
        return f"<details><summary>Show the list</summary>\n{listing}\n</details>"
    return listing


def _html_block(block: Block) -> str:
    if isinstance(block, Heading):
        return f"<h{block.level}>{_html_line(block.line)}</h{block.level}>"
    if isinstance(block, Table):
        rows = "".join(
            f"<tr><td>{_esc(name)}</td><td>{_esc(value)}</td></tr>\n" for name, value in block.rows
        )
        return f"<table>\n<tr><th>What</th><th>Number</th></tr>\n{rows}</table>"
    if isinstance(block, Items):
        return _html_items(block)
    if isinstance(block, Footer):
        return f"<footer>{_html_line(block.line)}</footer>"
    css_class = ' class="warn"' if block.warn else ""
    return f"<p{css_class}>{_html_line(block.line)}</p>"


def render_html(report: RunReport) -> str:
    body = "\n".join(_html_block(block) for block in _build(report))
    project, _ = _clean(report.run.project)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n<head>\n'
        '<meta charset="utf-8">\n'
        f'<meta http-equiv="Content-Security-Policy" content="{_esc(CSP)}">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{_esc('QA report: ' + project)}</title>\n"
        f"<style>{CSS}</style>\n"
        f"</head>\n<body>\n{body}\n</body>\n</html>\n"
    )


# --------------------------------------------------------------------------
# Terminal summary
# --------------------------------------------------------------------------


def _plain_line(line: Line) -> str:
    return "".join(_clean(p.text)[0] if isinstance(p, Data) else p for p in line)


def render_text_summary(report: RunReport) -> str:
    """A few lines for the terminal. Control characters are removed."""
    run, counts = report.run, report.counts
    sandbox_line, warning = _sandbox_parts(run)
    lines = [
        _plain_line([f"Run {run.id}: ", Data(run.project), " at ", Data(run.commit_sha[:7])]),
        _plain_line(sandbox_line),
    ]
    if warning is not None:
        lines.append(warning)
    lines += [
        f"Tests: {counts.tests_total} total, {counts.tests_passed} passed, "
        f"{counts.tests_failed} failed, {counts.tests_error} error, "
        f"{counts.tests_skipped} skipped, {counts.tests_flaky} flaky",
        f"Coverage: {_coverage_text(counts)}",
        f"Findings: {counts.findings_new} new, {counts.findings_known} known, "
        f"{counts.findings_resolved} resolved",
    ]
    if report.not_tested:
        lines.append(f"Not tested: {len(report.not_tested)} areas. See the report.")
    else:
        lines.append(NOTHING_SKIPPED)
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# Writing files
# --------------------------------------------------------------------------


def _write_private(path: Path, text: str) -> None:
    """Write a file that only the owner can read (mode 600).

    The text goes to a new temporary file first and is then moved in place.
    So a half-written report is never seen, and an old symlink with the same
    name is replaced, not followed.
    """
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".report-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def write_reports(report: RunReport, reports_dir: Path) -> tuple[Path, Path]:
    """Write run-<id>.md and run-<id>.html, plus latest.md and latest.html.

    Returns the paths of the two run-<id> files (Markdown, HTML).
    """
    reports_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    markdown = render_markdown(report)
    page = render_html(report)
    md_path = reports_dir / f"run-{report.run.id}.md"
    html_path = reports_dir / f"run-{report.run.id}.html"
    _write_private(md_path, markdown)
    _write_private(html_path, page)
    _write_private(reports_dir / "latest.md", markdown)
    _write_private(reports_dir / "latest.html", page)
    return md_path, html_path
