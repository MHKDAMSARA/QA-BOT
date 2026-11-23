"""Mask secret text before it is stored, logged or shown.

Rule (PLAN.md, section 9, rule 5): text flagged by the secret scanner is
masked in every text before it is stored.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

MASK_TEXT = "[masked secret]"

# Shorter strings are ignored: they would mask normal words.
MIN_SECRET_LENGTH = 6


class SecretMask:
    """Replaces known secret strings in a text. Never shows the strings."""

    __slots__ = ("_pattern", "_secrets")

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        unique = {s for s in secrets if isinstance(s, str) and len(s) >= MIN_SECRET_LENGTH}
        # Longest first: a long secret must go before a shorter part of it.
        self._secrets: tuple[str, ...] = tuple(sorted(unique, key=lambda s: (-len(s), s)))
        # One pass over the text, so the mask text itself is never masked again.
        self._pattern = re.compile("|".join(re.escape(s) for s in self._secrets)) if self._secrets else None

    def mask(self, text: str) -> str:
        if self._pattern is None:
            return text
        return self._pattern.sub(MASK_TEXT, text)

    def __len__(self) -> int:
        return len(self._secrets)

    def __repr__(self) -> str:
        return f"SecretMask({len(self._secrets)} strings)"

    __str__ = __repr__
