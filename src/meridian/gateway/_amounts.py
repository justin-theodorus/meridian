"""Exact amounts in request and response bodies, always as JSON strings."""

import re
from decimal import Decimal
from typing import Annotated

from pydantic import BeforeValidator, Field, PlainSerializer, WithJsonSchema

# Fits the database's numeric(18, 8) and the engine's 64-bit count of 1e-8 units.
_DECIMAL_PATTERN = r"^[0-9]{1,10}(\.[0-9]{1,8})?$"


ONE_UNIT = Decimal("1e-8")
"""The smallest amount."""


def _parse_decimal(value: object) -> Decimal:
    # A JSON number would already have been rounded to a binary float.
    if not isinstance(value, str) or not re.fullmatch(_DECIMAL_PATTERN, value):
        raise ValueError("must be a string with at most 10 whole and 8 decimal digits")
    return Decimal(value)


def format_amount(value: Decimal) -> str:
    return format(value.normalize(), "f")


Amount = Annotated[Decimal, PlainSerializer(format_amount, return_type=str)]
PositiveAmount = Annotated[
    Amount,
    BeforeValidator(_parse_decimal),
    Field(gt=0),
    WithJsonSchema({"type": "string", "pattern": _DECIMAL_PATTERN}),
]
