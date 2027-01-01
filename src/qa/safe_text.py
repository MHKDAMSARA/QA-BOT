from __future__ import annotations

import unicodedata

CUT_MARK = ' (cut)'


def _is_unsafe(ch: str) -> bool:
    category = unicodedata.category(ch)
    return category.startswith('C') or category in ('Zl', 'Zp')


def one_line(value: str, limit: int = 500) -> str:
    text = ' '.join(''.join(' ' if _is_unsafe(ch) else ch for ch in value).split())
    return text if len(text) <= limit else text[:limit] + CUT_MARK


def block(value: str, max_lines: int = 40, max_line_chars: int = 300) -> str:
    lines = value.expandtabs(4).splitlines()
    safe: list[str] = []
    for line in lines[:max_lines]:
        text = ''.join(' ' if _is_unsafe(ch) else ch for ch in line).rstrip()
        safe.append(text if len(text) <= max_line_chars else text[:max_line_chars] + CUT_MARK)
    if len(lines) > max_lines:
        safe.append(f'... ({len(lines) - max_lines} more lines are not shown)')
    return '\n'.join(safe)
