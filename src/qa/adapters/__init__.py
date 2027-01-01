from __future__ import annotations

from collections.abc import Callable

from qa.adapters.base import LanguageAdapter
from qa.adapters.python_pytest import PytestAdapter

_ADAPTERS: dict[str, Callable[[], LanguageAdapter]] = {
    PytestAdapter.name: PytestAdapter,
}


def available_adapters() -> list[str]:
    return sorted(_ADAPTERS)


def get_adapter(name: str) -> LanguageAdapter:
    make = _ADAPTERS.get(name)
    if make is None:
        known = ', '.join(available_adapters())
        raise KeyError(f'There is no language adapter "{name}". Known adapters: {known}.')
    return make()
