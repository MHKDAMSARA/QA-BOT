"""Turn a RunReport into Markdown, HTML and a short terminal text.

Every number comes from the RunReport (the store computed it).
Everything from findings and tests is untrusted text: it is escaped, never
shown as HTML or as a Markdown link, and long values are cut.
The word "bug" is used only for items that were reproduced or confirmed.
"""

from __future__ import annotations

import html
import os
import re
from pathlib import Path

from qa.models import FindingKind, ProofLevel, RunReport, SandboxLevel, StoredFinding

MAX_VALUE = 500

_PROOF = {
    ProofLevel.IDEA: "idea only",
    ProofLevel.TOOL_REPORTED: "reported by a tool",
    ProofLevel.REPRODUCED: "reproduced",
    ProofLevel.CONFIRMED: "confirmed by you",
}
_KIND = {
    FindingKind.TEST_FAILURE: "Test failures",
    FindingKind.FLAKY_TEST: "Flaky tests",
    FindingKind.SAST: "Code scan findings",
    FindingKind.DEPENDENCY: "Dependency findings",
    FindingKind.SECRET: "Secrets in the code",
}
_SANDBOX_NOTE = {
    SandboxLevel.NONE: "Commands ran on this machine. They were not isolated.",
    SandboxLevel.BASIC: "A plain container shares the kernel with the host. It is not a strong wall.",
}
_ALL_RUN = "Everything that was planned for this run was run."
_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()<>#+\-!|~&])")


def _clean(value: object) -> str:
    text = " ".join(str(value).split())
    text = "".join(ch for ch in text if ch.isprintable())
    return text if len(text) <= MAX_VALUE else text[:MAX_VALUE] + " (cut)"


def _md(value: object) -> str:
    return _MD_SPECIAL.sub(r"\\\1", _clean(value))


def _h(value: object) -> str:
    return html.escape(_clean(value), quote=True)


def _label(f: StoredFinding) -> str:
    """What to call the item. "bug" only with proof."""
    proven = f.proof_level in (ProofLevel.REPRODUCED, ProofLevel.CONFIRMED)
    if f.kind is FindingKind.TEST_FAILURE:
        return "reproduced failure (bug)" if proven else "test failure"
    if f.kind is FindingKind.FLAKY_TEST:
        return "flaky test"
    return "bug" if proven else "finding"


def _where(f: StoredFinding) -> str:
    if not f.path:
        return ""
    return f"{f.path}:{f.line}" if f.line else f.path


def _parts(f: StoredFinding) -> list[tuple[str, str]]:
    """(name, value) pairs of one finding. A secret shows no text."""
    parts = [("What", _label(f)), ("Proof", _PROOF[f.proof_level]), ("Severity", f.severity.value),
             ("Tool", f.tool), ("Rule", f.rule_id)]
    if _where(f):
        parts.append(("Where", _where(f)))
    if f.kind is not FindingKind.SECRET:
        if f.message:
            parts.append(("Message", f.message))
        if f.snippet:
            parts.append(("Code", f.snippet))
    return parts


def _coverage(report: RunReport) -> str:
    c = report.counts
    if c.lines_valid <= 0:
        return "not measured"
    return f"{100 * c.lines_covered / c.lines_valid:.1f}% ({c.lines_covered} of {c.lines_valid} lines)"


def _numbers(report: RunReport) -> list[tuple[str, str]]:
    c = report.counts
    return [
        ("Tests total", str(c.tests_total)), ("Tests passed", str(c.tests_passed)),
        ("Tests failed", str(c.tests_failed)), ("Tests with error", str(c.tests_error)),
        ("Tests skipped", str(c.tests_skipped)), ("Tests flaky", str(c.tests_flaky)),
        ("Coverage", _coverage(report)),
        ("Findings new", str(c.findings_new)), ("Findings known", str(c.findings_known)),
        ("Findings no longer seen", str(c.findings_resolved)),
    ]


def _grouped(findings: list[StoredFinding]) -> list[tuple[str, list[StoredFinding]]]:
    groups: dict[FindingKind, list[StoredFinding]] = {}
    for f in findings:
        groups.setdefault(f.kind, []).append(f)
    return [(_KIND[k], groups[k]) for k in FindingKind if k in groups]


def _sandbox_lines(report: RunReport) -> list[str]:
    lines = [report.run.sandbox_note or f"sandbox: {report.run.sandbox_level.value}"]
    note = _SANDBOX_NOTE.get(report.run.sandbox_level)
    if note:
        lines.append(note)
    return lines


def render_text_summary(report: RunReport) -> str:
    c = report.counts
    lines = [
        f"Run {report.run.id} of {_clean(report.run.project)} at {report.run.commit_sha[:10]}: {report.run.status.value}",
        *_sandbox_lines(report),
        f"Tests: {c.tests_total} total, {c.tests_passed} passed, {c.tests_failed} failed, "
        f"{c.tests_error} error, {c.tests_skipped} skipped, {c.tests_flaky} flaky",
        f"Coverage: {_coverage(report)}",
        f"Findings: {c.findings_new} new, {c.findings_known} known, {c.findings_resolved} no longer seen",
        f"Not tested: {len(report.not_tested)} item(s)",
    ]
    return "\n".join(lines)


def render_markdown(report: RunReport) -> str:
    run = report.run
    out = [f"# QA report: {_md(run.project)} at {_md(run.commit_sha[:10])}", "",
           f"Run {run.id}. Started {_md(run.started_at)}. Status: {run.status.value}.", ""]
    out += [f"{_md(line)}  " for line in _sandbox_lines(report)]
    out += ["", "## Numbers", "", "| What | Value |", "|---|---|"]
    out += [f"| {name} | {_md(value)} |" for name, value in _numbers(report)]

    def section(title: str, findings: list[StoredFinding], empty: str) -> None:
        out.extend(["", f"## {title}", ""])
        if not findings:
            out.append(empty)
            return
        for kind_title, items in _grouped(findings):
            out.extend([f"### {kind_title} ({len(items)})", ""])
            for f in items:
                out.append("- " + "; ".join(f"{name}: {_md(value)}" for name, value in _parts(f)))
            out.append("")

    section("New in this run", report.new_findings, "Nothing new.")
    section("Known from earlier runs", report.known_findings, "Nothing.")
    section("No longer seen", report.resolved_findings, "Nothing.")
    out += ["", "## Not tested, and why", ""]
    if report.not_tested:
        out += [f"- {_md(n.area)}: {_md(n.reason)}" for n in report.not_tested]
    else:
        out.append(_ALL_RUN)
    out += ["", "---", "Numbers come from the tool's database. A finding is not a bug until it is reproduced.", ""]
    return "\n".join(out)


_CSS = (
    "body{font-family:system-ui,sans-serif;max-width:60rem;margin:0 auto;padding:1rem;line-height:1.5;"
    "color:#1a1a1a;background:#fff;overflow-wrap:anywhere}"
    "table{border-collapse:collapse}td,th{border:1px solid #ccc;padding:.3rem .6rem;text-align:left}"
    "li{margin:.5rem 0}.note{background:#fff4d6;padding:.5rem;border-left:4px solid #c80}"
    "code{background:#f2f2f2;padding:0 .2rem}"
)


def render_html(report: RunReport) -> str:
    run = report.run
    out = [
        "<!doctype html>", '<html lang="en">', "<head>", '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">",
        f"<title>QA report {_h(run.project)}</title>", f"<style>{_CSS}</style>", "</head>", "<body>",
        f"<h1>QA report: {_h(run.project)} at {_h(run.commit_sha[:10])}</h1>",
        f"<p>Run {run.id}. Started {_h(run.started_at)}. Status: {_h(run.status.value)}.</p>",
        '<p class="note">' + "<br>".join(_h(line) for line in _sandbox_lines(report)) + "</p>",
        "<h2>Numbers</h2>", "<table>",
    ]
    out += [f"<tr><th>{_h(name)}</th><td>{_h(value)}</td></tr>" for name, value in _numbers(report)]
    out.append("</table>")

    def items(findings: list[StoredFinding]) -> list[str]:
        rows: list[str] = []
        for kind_title, group in _grouped(findings):
            rows.append(f"<h3>{_h(kind_title)} ({len(group)})</h3><ul>")
            for f in group:
                cells = "; ".join(f"<b>{_h(name)}:</b> {_h(value)}" for name, value in _parts(f))
                rows.append(f"<li>{cells}</li>")
            rows.append("</ul>")
        return rows

    out.append("<h2>New in this run</h2>")
    out += items(report.new_findings) or ["<p>Nothing new.</p>"]
    out.append("<h2>Known from earlier runs</h2>")
    if report.known_findings:
        out.append(f"<details><summary>{len(report.known_findings)} known item(s)</summary>")
        out += items(report.known_findings)
        out.append("</details>")
    else:
        out.append("<p>Nothing.</p>")
    out.append("<h2>No longer seen</h2>")
    out += items(report.resolved_findings) or ["<p>Nothing.</p>"]
    out.append("<h2>Not tested, and why</h2>")
    if report.not_tested:
        out.append("<ul>" + "".join(f"<li><b>{_h(n.area)}:</b> {_h(n.reason)}</li>" for n in report.not_tested) + "</ul>")
    else:
        out.append(f"<p>{_ALL_RUN}</p>")
    out += ["<hr>", "<p>Numbers come from the tool's database. A finding is not a bug until it is reproduced.</p>",
            "</body>", "</html>", ""]
    return "\n".join(out)


def _write_private(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def write_reports(report: RunReport, reports_dir: Path) -> tuple[Path, Path]:
    reports_dir.mkdir(parents=True, exist_ok=True)
    md, page = render_markdown(report), render_html(report)
    md_path = reports_dir / f"run-{report.run.id}.md"
    html_path = reports_dir / f"run-{report.run.id}.html"
    for path, text in ((md_path, md), (html_path, page), (reports_dir / "latest.md", md), (reports_dir / "latest.html", page)):
        _write_private(path, text)
    return md_path, html_path
