"""Shared validation for public identifiers."""

import json


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


def parse_json(content: bytes | str) -> object:
    """Never let a duplicate key silently override an error or a port setting."""
    return json.loads(content, object_pairs_hook=_unique_fields)


def require_id(value: str, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or not value.isprintable()
        or any(c.isspace() for c in value)
    ):
        raise ValueError(f"{field} must be a non-empty string without whitespace")
    return value
