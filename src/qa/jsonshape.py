"""Does a JSON value have the shape that a contract asks for?

A small checker for the part of JSON Schema that API contracts use most:
type, nullable, enum, const, properties, required, additionalProperties,
items, the size and number limits, allOf, anyOf, oneOf and local "$ref".

Rule: a word that this checker does not know is skipped, never guessed.
So it can miss a problem, but it does not report one that is not there.
("pattern" and "format" are skipped on purpose: their rules differ from
language to language.)
"""

from __future__ import annotations

from typing import Any

MAX_DEPTH = 40  # a contract can point to itself: stop there
_NAMES = {
    "null": "null",
    "boolean": "a boolean",
    "integer": "an integer",
    "number": "a number",
    "string": "a string",
    "array": "a list",
    "object": "an object",
}


def type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object" if isinstance(value, dict) else "unknown"


def _is_type(value: Any, name: str) -> bool:
    found = type_name(value)
    if name == "number":
        return found in ("number", "integer")
    if name == "integer":
        return found == "integer" or (found == "number" and float(value).is_integer())
    return found == name


def same(left: Any, right: Any) -> bool:
    """Equal as JSON: true is not 1, and 1 is 1.0."""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(same(a, b) for a, b in zip(left, right, strict=True))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(same(left[key], right[key]) for key in left)
    return bool(left == right)


def follow(reference: Any, root: Any) -> Any:
    """The part of the contract that a local reference ("#/a/b") points to, or None."""
    if not isinstance(reference, str) or not reference.startswith("#/"):
        return None
    node = root
    for part in reference[2:].split("/"):
        key = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def problem(value: Any, schema: Any, root: Any = None) -> str | None:
    """The first way in which the value does not fit the schema. None: it fits (as far as this checker knows)."""
    return _check(value, schema, root if root is not None else {}, "the answer", 0)


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check(value: Any, schema: Any, root: Any, where: str, depth: int) -> str | None:
    if schema is False:
        return f"{where} must not be there"
    if depth > MAX_DEPTH or not isinstance(schema, dict):
        return None
    if "$ref" in schema:
        target = follow(schema["$ref"], root)
        return None if target is None else _check(value, target, root, where, depth + 1)
    if value is None and schema.get("nullable") is True:
        return None

    types = schema.get("type")
    names = [name for name in (types if isinstance(types, list) else [types]) if isinstance(name, str)]
    if names and not any(_is_type(value, name) for name in names):
        wanted = " or ".join(_NAMES.get(name, name) for name in names)
        return f"{where} must be {wanted}, but it is {_NAMES.get(type_name(value), 'something else')}"
    options = schema.get("enum")
    if isinstance(options, list) and not any(same(value, option) for option in options):
        return f"{where} is not one of the allowed values"
    if "const" in schema and not same(value, schema["const"]):
        return f"{where} does not have the one allowed value"

    for part in schema.get("allOf") if isinstance(schema.get("allOf"), list) else []:
        found = _check(value, part, root, where, depth + 1)
        if found is not None:
            return found
    for word in ("anyOf", "oneOf"):
        forms = schema.get(word)
        if isinstance(forms, list) and forms and all(_check(value, form, root, where, depth + 1) is not None for form in forms):
            return f"{where} fits none of the allowed forms"

    if _number(value):
        low, high = schema.get("minimum"), schema.get("maximum")
        if _number(low) and value < low:
            return f"{where} is smaller than {low}"
        if _number(high) and value > high:
            return f"{where} is bigger than {high}"
        low, high = schema.get("exclusiveMinimum"), schema.get("exclusiveMaximum")
        if _number(low) and value <= low:
            return f"{where} must be bigger than {low}"
        if _number(high) and value >= high:
            return f"{where} must be smaller than {high}"
    if isinstance(value, str):
        low, high = schema.get("minLength"), schema.get("maxLength")
        if _number(low) and len(value) < low:
            return f"{where} is shorter than {low} characters"
        if _number(high) and len(value) > high:
            return f"{where} is longer than {high} characters"
    if isinstance(value, list):
        low, high = schema.get("minItems"), schema.get("maxItems")
        if _number(low) and len(value) < low:
            return f"{where} has fewer than {low} entries"
        if _number(high) and len(value) > high:
            return f"{where} has more than {high} entries"
        if "items" in schema:
            for index, item in enumerate(value):
                found = _check(item, schema["items"], root, f"{where}[{index}]", depth + 1)
                if found is not None:
                    return found
    if isinstance(value, dict):
        required = schema.get("required")
        for key in required if isinstance(required, list) else []:
            if isinstance(key, str) and key not in value:
                return f'{where} has no "{key}"'
        properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        extra = schema.get("additionalProperties")
        for key, item in value.items():
            if key in properties:
                found = _check(item, properties[key], root, f"{where}.{key}", depth + 1)
            elif extra is False:
                found = f'{where} has "{key}", which the contract does not allow'
            elif isinstance(extra, dict):
                found = _check(item, extra, root, f"{where}.{key}", depth + 1)
            else:
                found = None
            if found is not None:
                return found
    return None
