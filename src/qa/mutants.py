"""Small changes to Python code, for the mutation step.

PLAN.md, section 7, Phase 5, "The mutation step". A mutant is your code
with ONE small change, for example ``<`` became ``<=``. If all tests
still pass with that change, no test really checks that place: a gap in
the tests.

This module only makes the changed text. It reads and writes no file and
runs nothing. Two functions:

* ``points(source)``: every place where a change can be made, in a fixed order.
* ``apply(source, point)``: the whole source text with that one change.

The changes are few and simple on purpose, so each one is easy to read
in a report:

* a comparison (``<`` and ``<=``, ``>`` and ``>=``, ``==`` and ``!=``,
  ``is`` and ``is not``, ``in`` and ``not in``),
* ``+`` and ``-``, ``*`` and ``/``,
* ``and`` and ``or``, and a ``not`` that is taken away,
* ``True`` and ``False``, and a whole number that becomes one bigger,
* a ``return`` that gives back None.

Left alone: text, type hints, decorators, docstrings, ``assert`` lines
and the ``if __name__ == "__main__"`` part.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

MAX_SOURCE_BYTES = 400_000
MAX_POINTS = 5000  # of one file

_COMPARE: dict[type[ast.cmpop], tuple[type[ast.cmpop], str, str]] = {
    ast.Lt: (ast.LtE, "<", "<="),
    ast.LtE: (ast.Lt, "<=", "<"),
    ast.Gt: (ast.GtE, ">", ">="),
    ast.GtE: (ast.Gt, ">=", ">"),
    ast.Eq: (ast.NotEq, "==", "!="),
    ast.NotEq: (ast.Eq, "!=", "=="),
    ast.Is: (ast.IsNot, "is", "is not"),
    ast.IsNot: (ast.Is, "is not", "is"),
    ast.In: (ast.NotIn, "in", "not in"),
    ast.NotIn: (ast.In, "not in", "in"),
}
_ARITHMETIC: dict[type[ast.operator], tuple[type[ast.operator], str, str]] = {
    ast.Add: (ast.Sub, "+", "-"),
    ast.Sub: (ast.Add, "-", "+"),
    ast.Mult: (ast.Div, "*", "/"),
    ast.Div: (ast.Mult, "/", "*"),
}


@dataclass(frozen=True)
class Point:
    """One place where one change can be made."""

    index: int  # the position among all points of the file
    line: int
    function: str  # "Class.method", or "" outside every function
    operator: str  # a short name of the kind of change, for example "compare"
    before: str
    after: str

    @property
    def words(self) -> str:
        """The change in words, for a report."""
        if self.operator == "return":
            return "the returned value became None"
        if self.operator == "not":
            return "a `not` was taken away"
        return f"`{self.before}` became `{self.after}`"


class MutantError(Exception):
    """The source cannot be changed. The text is one simple sentence."""


def _is_text(node: ast.expr) -> bool:
    return isinstance(node, ast.JoinedStr) or (isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)))


def _is_main_check(node: ast.stmt) -> bool:
    test = node.test if isinstance(node, ast.If) else None
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == "__main__"
    )


class _Walker(ast.NodeTransformer):
    """Goes through the code in a fixed order. It lists the points, or it makes the change at one of them."""

    def __init__(self, change_at: int | None = None) -> None:
        self.change_at = change_at
        self.found: list[Point] = []
        self._names: list[str] = []

    def _point(self, node: ast.AST, operator: str, before: str, after: str) -> bool:
        """Note this place. True: this is the one that must be changed now."""
        index = len(self.found)
        line = int(getattr(node, "lineno", 0))
        self.found.append(Point(index, line, ".".join(self._names), operator, before, after))
        return index == self.change_at

    # ---- what is left alone ----

    def visit_Assert(self, node: ast.Assert) -> ast.AST:  # noqa: N802
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:  # noqa: N802
        if node.value is not None:
            node.value = self.visit(node.value)
        return node

    def visit_If(self, node: ast.If) -> ast.AST:  # noqa: N802
        return node if _is_main_check(node) else self.generic_visit(node)

    def _body(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> ast.AST:
        self._names.append(node.name)
        start = 1 if node.body and isinstance(node.body[0], ast.Expr) and _is_text(node.body[0].value) else 0
        node.body[start:] = [self.visit(statement) for statement in node.body[start:]]  # no docstring
        self._names.pop()
        return node  # decorators, type hints and default values are left alone

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _body  # noqa: N815

    def visit_Module(self, node: ast.Module) -> ast.AST:  # noqa: N802
        start = 1 if node.body and isinstance(node.body[0], ast.Expr) and _is_text(node.body[0].value) else 0
        node.body[start:] = [self.visit(statement) for statement in node.body[start:]]
        return node

    # ---- the changes ----

    def visit_Compare(self, node: ast.Compare) -> ast.AST:  # noqa: N802
        self.generic_visit(node)
        swap = _COMPARE.get(type(node.ops[0]))
        if swap is not None and self._point(node, "compare", swap[1], swap[2]):
            node.ops[0] = swap[0]()
        return node

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:  # noqa: N802
        self.generic_visit(node)
        swap = _ARITHMETIC.get(type(node.op))
        # "+" between pieces of text is not arithmetic.
        if swap is not None and not _is_text(node.left) and not _is_text(node.right):
            if self._point(node, "arithmetic", swap[1], swap[2]):
                node.op = swap[0]()
        return node

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.AST:  # noqa: N802
        self.generic_visit(node)
        is_and = isinstance(node.op, ast.And)
        if self._point(node, "logic", "and" if is_and else "or", "or" if is_and else "and"):
            node.op = ast.Or() if is_and else ast.And()
        return node

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:  # noqa: N802
        self.generic_visit(node)
        if isinstance(node.op, ast.Not) and self._point(node, "not", "not", ""):
            return node.operand
        return node

    def visit_Constant(self, node: ast.Constant) -> ast.AST:  # noqa: N802
        value = node.value
        if isinstance(value, bool):
            if self._point(node, "constant", str(value), str(not value)):
                return ast.copy_location(ast.Constant(value=not value), node)
        elif type(value) is int and abs(value) < 10**9:
            if self._point(node, "number", str(value), str(value + 1)):
                return ast.copy_location(ast.Constant(value=value + 1), node)
        return node

    def visit_Return(self, node: ast.Return) -> ast.AST:  # noqa: N802
        self.generic_visit(node)
        gives_none = node.value is None or (isinstance(node.value, ast.Constant) and node.value.value is None)
        if not gives_none and self._point(node, "return", "", "None"):
            node.value = ast.copy_location(ast.Constant(value=None), node)
        return node


def _parse(source: str) -> ast.Module:
    if len(source.encode("utf-8", "replace")) > MAX_SOURCE_BYTES:
        raise MutantError("The file is too big for the mutation step.")
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        raise MutantError("The file is not Python code that this tool can read.") from None


def points(source: str) -> list[Point]:
    """Every place of the source where one change can be made. Raises MutantError."""
    walker = _Walker()
    try:
        walker.visit(_parse(source))
    except RecursionError:
        raise MutantError("The code is nested too deep for the mutation step.") from None
    return walker.found[:MAX_POINTS]


def apply(source: str, point: Point) -> str:
    """The whole source with the one change of ``point``. Raises MutantError.

    The text is written again from the code tree, so comments and the
    layout are gone. That is fine: the changed file is only run, never kept.
    """
    walker = _Walker(change_at=point.index)
    tree = walker.visit(_parse(source))
    if point.index >= len(walker.found) or walker.found[point.index] != point:
        raise MutantError("This change does not belong to this source text.")
    ast.fix_missing_locations(tree)
    return ast.unparse(tree) + "\n"
