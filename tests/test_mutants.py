"""Tests for the small changes of the mutation step (qa.mutants). Nothing is run here except tiny functions."""

from __future__ import annotations

import ast

import pytest

from qa.mutants import MutantError, Point, apply, points

SOURCE = '''\
"""A module. This text has 1 < 2 and True in it, and it is left alone."""

LIMIT = 10


def total(prices, discount=0):
    """Sum minus discount: 3 - 1."""
    if not prices:
        return 0
    result = sum(prices) - discount
    if result < 0 and discount > LIMIT:
        return 0
    return result


class Basket:
    size: int = 3

    @property
    def is_empty(self) -> bool:
        assert self.size > 0, "a size of 0 makes no sense"
        return len(self.items) == 0


def label(name):
    return "item: " + name


if __name__ == "__main__":
    print(total([1, 2]) + 5)
'''


def _found() -> list[tuple[str, str, str, str, int]]:
    return [(p.function, p.operator, p.before, p.after, p.line) for p in points(SOURCE)]


def test_every_place_for_a_change_is_listed_in_a_fixed_order() -> None:
    assert _found() == [
        ("", "number", "10", "11", 3),
        ("total", "not", "not", "", 8),
        ("total", "number", "0", "1", 9),
        ("total", "return", "", "None", 9),
        ("total", "arithmetic", "-", "+", 10),
        ("total", "number", "0", "1", 11),
        ("total", "compare", "<", "<=", 11),
        ("total", "compare", ">", ">=", 11),
        ("total", "logic", "and", "or", 11),
        ("total", "number", "0", "1", 12),
        ("total", "return", "", "None", 12),
        ("total", "return", "", "None", 13),
        ("Basket", "number", "3", "4", 17),
        ("Basket.is_empty", "number", "0", "1", 22),
        ("Basket.is_empty", "compare", "==", "!=", 22),
        ("Basket.is_empty", "return", "", "None", 22),
        ("label", "return", "", "None", 26),
    ]
    assert points(SOURCE) == points(SOURCE)
    assert [point.index for point in points(SOURCE)] == list(range(17))


def test_what_is_left_alone() -> None:
    lines = {line for _function, _operator, _before, _after, line in _found()}
    assert 1 not in lines and 7 not in lines  # docstrings
    assert 6 not in lines  # the default value of a parameter
    assert 21 not in lines  # an assert line
    assert not lines & {29, 30}  # the "__main__" part
    # "+" between pieces of text is not arithmetic, and text is never changed.
    assert not [found for found in _found() if found[0] == "label" and found[1] != "return"]


def test_each_change_is_one_small_change_and_still_python() -> None:
    plain = ast.unparse(ast.parse(SOURCE)) + "\n"
    seen = set()
    for point in points(SOURCE):
        changed = apply(SOURCE, point)
        compile(changed, "changed.py", "exec")  # it is valid Python
        assert changed != plain and changed not in seen
        seen.add(changed)
        differ = [(a, b) for a, b in zip(plain.splitlines(), changed.splitlines(), strict=True) if a != b]
        assert len(differ) == 1, point  # exactly one line is different

    by_words = {(point.function, point.words, point.line): apply(SOURCE, point) for point in points(SOURCE)}
    assert "LIMIT = 11" in by_words[("", "`10` became `11`", 3)]
    assert "    if prices:" in by_words[("total", "a `not` was taken away", 8)]
    assert "result = sum(prices) + discount" in by_words[("total", "`-` became `+`", 10)]
    assert "if result <= 0 and discount > LIMIT:" in by_words[("total", "`<` became `<=`", 11)]
    assert "if result < 0 or discount > LIMIT:" in by_words[("total", "`and` became `or`", 11)]
    assert "        return None\n    return result" in by_words[("total", "the returned value became None", 12)]
    assert "return len(self.items) != 0" in by_words[("Basket.is_empty", "`==` became `!=`", 22)]


def test_a_change_really_changes_what_the_code_does() -> None:
    def run(text: str) -> object:
        space: dict[str, object] = {}
        exec(compile(text, "code.py", "exec"), space)  # noqa: S102 - a tiny fixed function of this test
        return space["total"]([5, 6], 1)  # type: ignore[operator]

    minus = next(point for point in points(SOURCE) if point.operator == "arithmetic")
    assert run(SOURCE) == 10 and run(apply(SOURCE, minus)) == 12


def test_more_kinds_of_change() -> None:
    source = "def f(a, b):\n    ok = True\n    if a is None or b in (1, 2):\n        return a * b >= a / b\n    return ok\n"
    found = {(point.operator, point.before, point.after) for point in points(source)}
    assert found == {
        ("constant", "True", "False"),
        ("compare", "is", "is not"),
        ("compare", "in", "not in"),
        ("number", "1", "2"),
        ("number", "2", "3"),
        ("logic", "or", "and"),
        ("arithmetic", "*", "/"),
        ("arithmetic", "/", "*"),
        ("compare", ">=", ">"),
        ("return", "", "None"),
    }
    # "return None" and a bare "return" already give None: there is nothing to change.
    assert points("def f():\n    return None\n\ndef g():\n    return\n") == []


def test_problems_are_one_sentence() -> None:
    with pytest.raises(MutantError, match="is not Python code"):
        points("def broken(:\n")
    with pytest.raises(MutantError, match="too big"):
        points("x = 1\n" * 100_000)
    other = Point(index=0, line=1, function="", operator="number", before="7", after="8")
    with pytest.raises(MutantError, match="does not belong to this source"):
        apply("x = 1\n", other)
    with pytest.raises(MutantError, match="does not belong to this source"):
        apply("x = 1\n", Point(index=99, line=1, function="", operator="number", before="1", after="2"))
