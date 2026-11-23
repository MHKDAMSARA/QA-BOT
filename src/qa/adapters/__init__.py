"""Language adapters, looked up by name.

The name is the value of ``project.language`` in qa.toml.
"""

from __future__ import annotations

from collections.abc import Callable

from qa.adapters.base import LanguageAdapter
from qa.adapters.python_pytest import PytestAdapter

# name -> a function that makes a new adapter
_ADAPTERS: dict[str, Callable[[], LanguageAdapter]] = {
    PytestAdapter.name: PytestAdapter,
}


def available_adapters() -> list[str]:
    """The known adapter names, sorted."""
    return sorted(_ADAPTERS)


def get_adapter(name: str) -> LanguageAdapter:
    """Return a new adapter for ``name``.

    Raises ``KeyError`` for an unknown name. The message is in ``args[0]``.
    """
    make = _ADAPTERS.get(name)
    if make is None:
        known = ", ".join(available_adapters())
        raise KeyError(f'There is no language adapter "{name}". Known adapters: {known}.')
    return make()
