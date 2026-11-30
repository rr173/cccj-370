"""Exact rational arithmetic helpers.

Coordinates, segment fractions and every derived geometric quantity are kept
as :class:`fractions.Fraction`.  Nothing in the service ever converts a point
or a fraction to a floating point number, so entrance positions are always
reconstructed by exact affine interpolation rather than an approximate
distance.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Any, Tuple

ZERO = Fraction(0)
ONE = Fraction(1)


def as_rational(value: Any, field: str = "value") -> Fraction:
    """Coerce a JSON-ish input into an exact :class:`Fraction`.

    Accepted forms:

    * an integer;
    * a decimal string such as ``"1.5"`` or ``"-3"``;
    * an explicit fraction string ``"p/q"`` (q > 0);
    * a two-element array ``[p, q]``;
    * an object ``{"num": p, "den": q}``.
    """

    if isinstance(value, bool):  # bool is an int subclass but never meaningful
        raise ValueError(f"{field} must be a rational number, not boolean")
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, Fraction):
        return value
    if isinstance(value, float):
        # Reject floats deliberately: callers must send exact inputs.
        raise ValueError(
            f"{field} must be an integer or rational string, got approximate float"
        )
    if isinstance(value, list) and len(value) == 2:
        num, den = value
        return _make_fraction(_as_int(num, f"{field}.num"), _as_int(den, f"{field}.den"), field)
    if isinstance(value, dict) and "num" in value and "den" in value:
        return _make_fraction(
            _as_int(value["num"], f"{field}.num"),
            _as_int(value["den"], f"{field}.den"),
            field,
        )
    if isinstance(value, str):
        text = value.strip()
        if "/" in text:
            num_s, den_s = text.split("/", 1)
            return _make_fraction(
                _parse_int(num_s.strip(), f"{field}.num"),
                _parse_int(den_s.strip(), f"{field}.den"),
                field,
            )
        return Fraction(_parse_int(text.replace(".", ""), field), 10 ** _decimal_places(text))
    raise ValueError(f"{field} must be an integer or rational value, got {type(value).__name__}")


def _make_fraction(num: int, den: int, field: str) -> Fraction:
    if den == 0:
        raise ValueError(f"{field} has zero denominator")
    if den < 0:
        num, den = -num, -den
    return Fraction(num, den)


def _as_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an integer")
    return value


def _parse_int(text: str, field: str) -> int:
    if not text or text in ("-", "+"):
        raise ValueError(f"{field} is not a valid integer")
    return int(text)


def _decimal_places(text: str) -> int:
    if "." not in text:
        return 0
    head, tail = text.split(".", 1)
    if not head.strip("-+") and not tail:
        raise ValueError("malformed decimal")
    return len(tail)


def parse_point(value: Any, field: str = "point") -> Tuple[Fraction, Fraction]:
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError(f"{field} must be a [x, y] pair of rational values")
    return as_rational(value[0], f"{field}.x"), as_rational(value[1], f"{field}.y")


def fraction_in_unit_interval(value: Any, field: str) -> Fraction:
    t = as_rational(value, field)
    if t < ZERO or t > ONE:
        raise ValueError(f"{field} must lie in [0, 1], got {format_rational(t)}")
    return t


def format_rational(value: Fraction) -> str:
    """Stable exact serialization: integer when possible, else ``p/q``."""

    value = Fraction(value)
    if value.denominator == 1:
        return str(value.numerator)
    return f"{value.numerator}/{value.denominator}"


def format_point(point: Tuple[Fraction, Fraction]) -> dict:
    return {"x": format_rational(point[0]), "y": format_rational(point[1])}


def lerp(a: Tuple[Fraction, Fraction], b: Tuple[Fraction, Fraction], t: Fraction):
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
