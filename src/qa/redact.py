from __future__ import annotations

import re
from collections.abc import Iterable

MASK_TEXT = '[masked secret]'

MIN_SECRET_LENGTH = 6


class SecretMask:
    __slots__ = ('_pattern', '_secrets')

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        unique = {s for s in secrets if isinstance(s, str) and len(s) >= MIN_SECRET_LENGTH}
        self._secrets: tuple[str, ...] = tuple(sorted(unique, key=lambda s: (-len(s), s)))
        self._pattern = re.compile('|'.join(re.escape(s) for s in self._secrets)) if self._secrets else None

    def mask(self, text: str) -> str:
        if self._pattern is None:
            return text
        return self._pattern.sub(MASK_TEXT, text)

    def __len__(self) -> int:
        return len(self._secrets)

    def __repr__(self) -> str:
        return f'SecretMask({len(self._secrets)} strings)'

    __str__ = __repr__
