"""Exact amounts in request and response bodies, always as JSON strings."""

import re
from decimal import Decimal
from typing import Annotated

from pydantic import BeforeValidator, Field, PlainSerializer, WithJsonSchema

# Fits the database's numeric(18, 8) and the engine's 64-bit count of 1e-8 units.
_DECIMAL_PATTERN = r"^[0-9]{1,10}(\.[0-9]{1,8})?$"
# As many digits as `format_amount` keeps.
_SIGNED_PATTERN = r"^-?[0-9]{1,20}(\.[0-9]{1,8})?$"
# A rate from IDR to another currency is so small that 8 decimals would leave it 4 digits.
_RATE_PATTERN = r"^[0-9]{1,10}(\.[0-9]{1,18})?$"

ONE_UNIT = Decimal("1e-8")
"""The smallest amount."""


def _parse_decimal(value: object) -> Decimal:
    # A JSON number would already have been rounded to a binary float.
    if not isinstance(value, str) or not re.fullmatch(_DECIMAL_PATTERN, value):
        raise ValueError("must be a string with at most 10 whole and 8 decimal digits")
    return Decimal(value)


def _parse_rate(value: object) -> Decimal:
    if not isinstance(value, str) or not re.fullmatch(_RATE_PATTERN, value):
        raise ValueError("must be a string with at most 10 whole and 18 decimal digits")
    return Decimal(value)


def _parse_signed(value: object) -> Decimal:
    if not isinstance(value, str) or not re.fullmatch(_SIGNED_PATTERN, value):
        raise ValueError("must be a string with at most 20 whole and 8 decimal digits")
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
SignedAmount = Annotated[
    Amount,
    BeforeValidator(_parse_signed),
    WithJsonSchema({"type": "string", "pattern": _SIGNED_PATTERN}),
]
"""A figure of a Backtest, which no Order or booking is made of."""
PositiveRate = Annotated[
    Decimal,
    BeforeValidator(_parse_rate),
    Field(gt=0),
    WithJsonSchema({"type": "string", "pattern": _RATE_PATTERN}),
]
