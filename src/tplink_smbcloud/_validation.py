"""Shared validation for public inputs."""

import json
import math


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


def validate_min_power_w(value: object) -> float:
    """Accept a finite, non-negative threshold, including an explicit zero."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            watts = float(value)
        except OverflowError:
            pass
        else:
            if math.isfinite(watts) and watts >= 0:
                return watts
    raise ValueError("min_power_w must be a finite non-negative number")
