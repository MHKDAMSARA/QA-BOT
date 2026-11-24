"""Make untrusted text safe to print in a terminal.

Test messages, scanner output, file names, commit messages and code can
hold control characters. In a terminal they can move the cursor, change
colours or hide text. So they are removed before anything is printed.
"""

from __future__ import annotations

import unicodedata

CUT_MARK = " (cut)"


def _is_unsafe(ch: str) -> bool:
    # "C": control and format characters (also the ones that turn the
    # reading direction around). "Zl" and "Zp": other kinds of line breaks.
    category = unicodedata.category(ch)
    return category.startswith("C") or category in ("Zl", "Zp")


def one_line(value: str, limit: int = 500) -> str:
    """One safe line: no control characters, no line breaks, cut if long."""
    text = " ".join("".join(" " if _is_unsafe(ch) else ch for ch in value).split())
    return text if len(text) <= limit else text[:limit] + CUT_MARK


def block(value: str, max_lines: int = 40, max_line_chars: int = 300) -> str:
    """Safe text that keeps its lines and its indentation (for code)."""
    lines = value.expandtabs(4).splitlines()
    safe: list[str] = []
    for line in lines[:max_lines]:
        text = "".join(" " if _is_unsafe(ch) else ch for ch in line).rstrip()
        safe.append(text if len(text) <= max_line_chars else text[:max_line_chars] + CUT_MARK)
    if len(lines) > max_lines:
        safe.append(f"... ({len(lines) - max_lines} more lines are not shown)")
    return "\n".join(safe)
