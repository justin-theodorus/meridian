"""The CSV form of a Venue's records, for a Reconciliation without the Venue's API.

One file has both kinds of row, told apart by the `record` column. A row leaves the columns of the
other kind empty:

    record,asset,amount,venue_fill_id,symbol,side,price,quantity,fee,fee_asset,filled_at
    balance,BTC,1.5,,,,,,,,
    fill,,,BTCUSDT-7-3,BTCUSDT,BUY,60000,0.5,0.001,BNB,2026-01-02T03:04:05Z
"""

import csv
import io
import re
from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)

from meridian.bus.events import Side, Symbol
from meridian.ledger import VenueFill, VenueRecords

MEDIA_TYPE = "text/csv"
COLUMNS = (
    "record",
    "asset",
    "amount",
    "venue_fill_id",
    "symbol",
    "side",
    "price",
    "quantity",
    "fee",
    "fee_asset",
    "filled_at",
)
_MAX_PROBLEMS = 20
# Bounded, because an exponent or endless digits could make an amount too large to work with.
_AMOUNT_PATTERN = r"[0-9]{1,30}(\.[0-9]{1,18})?"


class InvalidVenueRecordsError(Exception):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def _parse_amount(value: object) -> Decimal:
    if not isinstance(value, str) or not re.fullmatch(_AMOUNT_PATTERN, value):
        raise ValueError("must be a number with at most 30 whole and 18 decimal digits")
    return Decimal(value)


def _parse_time(value: object) -> datetime:
    # Pydantic would also take a bare number, as seconds since 1970.
    try:
        return datetime.fromisoformat(value if isinstance(value, str) else "")
    except ValueError:
        raise ValueError("must be an ISO 8601 time with a time zone") from None


def _require_plain(value: str) -> str:
    if not value.isprintable() or " " in value:
        raise ValueError("must be printable and without spaces")
    return value


_Amount = Annotated[Decimal, BeforeValidator(_parse_amount)]
_PositiveAmount = Annotated[_Amount, Field(gt=0)]
_Name = Annotated[str, StringConstraints(max_length=128), AfterValidator(_require_plain)]


class _Row(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _BalanceRow(_Row):
    record: Literal["balance"]
    asset: _Name
    amount: _Amount


class _FillRow(_Row):
    record: Literal["fill"]
    venue_fill_id: _Name
    symbol: Symbol
    side: Side
    price: _PositiveAmount
    quantity: _PositiveAmount
    fee: _Amount
    fee_asset: _Name
    filled_at: Annotated[AwareDatetime, BeforeValidator(_parse_time)]


_ANY_ROW: TypeAdapter[_BalanceRow | _FillRow] = TypeAdapter(
    Annotated[_BalanceRow | _FillRow, Field(discriminator="record")]
)


def parse_venue_records(content: bytes) -> VenueRecords:
    """Raises `InvalidVenueRecordsError`, which names the lines that are wrong."""
    try:
        # Spreadsheets put a byte order mark first.
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise InvalidVenueRecordsError(["the CSV is not UTF-8"]) from None
    balances: dict[str, Decimal] = {}
    fills: dict[str, VenueFill] = {}
    problems: list[str] = []
    for line, cells in _rows(text):
        try:
            row = _ANY_ROW.validate_python(cells)
        except ValidationError as error:
            problems += [f"line {line}: {_describe(error)}"]
        else:
            match row:
                case _BalanceRow() if row.asset in balances:
                    problems += [f"line {line}: a second balance of the same asset"]
                case _BalanceRow():
                    balances[row.asset] = row.amount
                case _FillRow() if row.venue_fill_id in fills:
                    problems += [f"line {line}: a second fill with the same venue_fill_id"]
                case _FillRow():
                    fills[row.venue_fill_id] = VenueFill(**row.model_dump(exclude={"record"}))
        if len(problems) == _MAX_PROBLEMS:
            break
    if problems:
        raise InvalidVenueRecordsError(problems)
    return VenueRecords(balances=balances, fills=list(fills.values()))


def _rows(text: str) -> Iterator[tuple[int, dict[str, str]]]:
    """Each row's line and its cells that are not empty."""
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    try:
        header = next(reader, [])
        if sorted(header) != sorted(COLUMNS):
            raise InvalidVenueRecordsError([f"the columns must be {', '.join(COLUMNS)}"])
        for cells in reader:
            if not cells:
                continue
            if len(cells) != len(header):
                raise InvalidVenueRecordsError(
                    [f"line {reader.line_num}: has {len(cells)} cells instead of {len(header)}"]
                )
            yield (
                reader.line_num,
                {name: cell for name, cell in zip(header, cells, strict=True) if cell},
            )
    except csv.Error as error:
        raise InvalidVenueRecordsError([f"line {reader.line_num}: {error}"]) from None


def _describe(error: ValidationError) -> str:
    # The location starts with the kind of row, which the reader can see.
    return ", ".join(
        f"{each['loc'][-1] if each['loc'] else 'record'}: {each['msg']}" for each in error.errors()
    )
