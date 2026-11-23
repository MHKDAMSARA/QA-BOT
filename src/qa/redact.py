"""Mask secrets in text before it is stored, logged or shown.

The mask is built from the secret strings that the secret scanner found.
It lives only in memory. It never shows its strings.
"""

from __future__ import annotations

from collections.abc import Iterable

MASK_TEXT = "[masked secret]"
MIN_SECRET_LENGTH = 6  # shorter strings would mask normal words


class SecretMask:
    def __init__(self, secrets: Iterable[str] = ()) -> None:
        unique = {s.strip() for s in secrets if s and len(s.strip()) >= MIN_SECRET_LENGTH}
        # Longest first, so a secret that contains another one is masked whole.
        self._secrets: list[str] = sorted(unique, key=len, reverse=True)

    def mask(self, text: str | None) -> str | None:
        if not text:
            return text
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, MASK_TEXT)
        return text

    def mask_str(self, text: str) -> str:
        return self.mask(text) or ""

    def __len__(self) -> int:
        return len(self._secrets)

    def __repr__(self) -> str:
        return f"SecretMask({len(self._secrets)} secrets)"

    __str__ = __repr__
