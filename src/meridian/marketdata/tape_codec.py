"""How raw Venue messages and normalized market events are laid out in Tape records.

Each record type has one fixed layout. Recorded Tapes must stay readable, so a layout never
changes: a new one gets a new record type. Everything is little-endian and packed:

    every payload        receive timestamp i64 (ns), symbol length u8, symbol (UTF-8), then:

    1  raw message       the stream message exactly as received; its symbol is empty
    2  raw snapshot      the REST depth response body exactly as received
    16 book snapshot     Venue sequence u64, levels
    17 book update       exchange timestamp i64 (ns), first and last Venue sequence u64, levels
    18 trade             exchange timestamp i64 (ns), Venue sequence u64, side u8, price i64,
                         size i64
    19 Gap               first and last Venue sequence u64

    levels               count u32, then per level: side u8, price i64, size i64

Side is 1 for BUY and 2 for SELL. Prices and sizes are whole multiples of 0.00000001.
"""

import struct
from dataclasses import dataclass
from decimal import Decimal
from enum import IntEnum

from meridian.marketdata._events import (
    BookSnapshot,
    BookUpdate,
    Gap,
    MarketEvent,
    PriceLevel,
    Side,
    Trade,
)


class MarketRecordType(IntEnum):
    """Tape record types of market data. Types from 256 up are left for the live Simulator."""

    BINANCE_RAW_MESSAGE = 1
    BINANCE_RAW_SNAPSHOT = 2
    BOOK_SNAPSHOT = 16
    BOOK_UPDATE = 17
    TRADE = 18
    GAP = 19


@dataclass(frozen=True, slots=True)
class RawMessage:
    """A Binance stream message exactly as received."""

    receive_ts_ns: int
    body: bytes


@dataclass(frozen=True, slots=True)
class RawSnapshot:
    """A Binance REST depth response exactly as received; the body does not name its symbol."""

    symbol: str
    receive_ts_ns: int
    body: bytes


type MarketRecord = RawMessage | RawSnapshot | MarketEvent

_PREFIX = struct.Struct("<qB")
_SNAPSHOT = struct.Struct("<Q")
_UPDATE = struct.Struct("<qQQ")
_TRADE = struct.Struct("<qQBqq")
_GAP = struct.Struct("<QQ")
_LEVEL_COUNT = struct.Struct("<I")
_LEVEL = struct.Struct("<Bqq")

_DECIMAL_PLACES = 8
_SIDE_CODES = {Side.BUY: 1, Side.SELL: 2}
_SIDES = {code: side for side, code in _SIDE_CODES.items()}


def encode_market_record(record: MarketRecord) -> tuple[MarketRecordType, bytes]:
    """Return the Tape record type and payload for a raw message or normalized event.

    Raises ValueError if a value does not fit the layout, rather than rounding it.
    """
    try:
        record_type, symbol, body = _encode_body(record)
        encoded_symbol = symbol.encode()
        prefix = _PREFIX.pack(record.receive_ts_ns, len(encoded_symbol))
    except (struct.error, ArithmeticError) as error:
        raise ValueError(
            f"{type(record).__name__} does not fit its Tape layout: {error}"
        ) from error
    return record_type, prefix + encoded_symbol + body


def decode_market_record(record_type: int, payload: bytes) -> MarketRecord:
    """Rebuild what `encode_market_record` was given. Raises ValueError for anything else."""
    try:
        return _decode(MarketRecordType(record_type), payload)
    except (struct.error, KeyError) as error:
        raise ValueError(f"malformed payload for record type {record_type}: {error}") from error


def market_record_symbol(payload: bytes) -> str:
    """Read only the symbol of an encoded market record. It is empty for a raw message."""
    try:
        _, length = _PREFIX.unpack_from(payload)
    except struct.error as error:
        raise ValueError(f"malformed market record payload: {error}") from error
    symbol = payload[_PREFIX.size : _PREFIX.size + length]
    if len(symbol) != length:
        raise ValueError(f"market record payload ends inside its symbol: {payload!r}")
    return symbol.decode()


def _encode_body(record: MarketRecord) -> tuple[MarketRecordType, str, bytes]:
    match record:
        case RawMessage(body=body):
            return MarketRecordType.BINANCE_RAW_MESSAGE, "", body
        case RawSnapshot(symbol=symbol, body=body):
            return MarketRecordType.BINANCE_RAW_SNAPSHOT, symbol, body
        case BookSnapshot():
            body = _SNAPSHOT.pack(record.venue_sequence) + _encode_levels(record.levels)
            return MarketRecordType.BOOK_SNAPSHOT, record.symbol, body
        case BookUpdate():
            head = _UPDATE.pack(
                record.exchange_ts_ns, record.first_venue_sequence, record.last_venue_sequence
            )
            return MarketRecordType.BOOK_UPDATE, record.symbol, head + _encode_levels(record.levels)
        case Trade():
            body = _TRADE.pack(
                record.exchange_ts_ns,
                record.venue_sequence,
                _SIDE_CODES[record.side],
                _to_fixed(record.price),
                _to_fixed(record.size),
            )
            return MarketRecordType.TRADE, record.symbol, body
        case Gap():
            body = _GAP.pack(record.first_venue_sequence, record.last_venue_sequence)
            return MarketRecordType.GAP, record.symbol, body


def _decode(record_type: MarketRecordType, payload: bytes) -> MarketRecord:
    receive_ts_ns, symbol_length = _PREFIX.unpack_from(payload)
    body_start = _PREFIX.size + symbol_length
    symbol = payload[_PREFIX.size : body_start].decode()
    body = payload[body_start:]
    match record_type:
        case MarketRecordType.BINANCE_RAW_MESSAGE:
            return RawMessage(receive_ts_ns, body)
        case MarketRecordType.BINANCE_RAW_SNAPSHOT:
            return RawSnapshot(symbol, receive_ts_ns, body)
        case MarketRecordType.BOOK_SNAPSHOT:
            (sequence,) = _SNAPSHOT.unpack_from(body)
            levels = _decode_levels(body[_SNAPSHOT.size :])
            return BookSnapshot(symbol, receive_ts_ns, sequence, levels)
        case MarketRecordType.BOOK_UPDATE:
            exchange_ts_ns, first, last = _UPDATE.unpack_from(body)
            levels = _decode_levels(body[_UPDATE.size :])
            return BookUpdate(symbol, exchange_ts_ns, receive_ts_ns, first, last, levels)
        case MarketRecordType.TRADE:
            exchange_ts_ns, sequence, side, price, size = _TRADE.unpack(body)
            return Trade(
                symbol,
                exchange_ts_ns,
                receive_ts_ns,
                sequence,
                _SIDES[side],
                _from_fixed(price),
                _from_fixed(size),
            )
        case MarketRecordType.GAP:
            first, last = _GAP.unpack(body)
            return Gap(symbol, receive_ts_ns, first, last)


def _encode_levels(levels: tuple[PriceLevel, ...]) -> bytes:
    return _LEVEL_COUNT.pack(len(levels)) + b"".join(
        _LEVEL.pack(_SIDE_CODES[level.side], _to_fixed(level.price), _to_fixed(level.size))
        for level in levels
    )


def _decode_levels(data: bytes) -> tuple[PriceLevel, ...]:
    (count,) = _LEVEL_COUNT.unpack_from(data)
    levels = tuple(
        PriceLevel(_SIDES[side], _from_fixed(price), _from_fixed(size))
        for side, price, size in _LEVEL.iter_unpack(data[_LEVEL_COUNT.size :])
    )
    if len(levels) != count:
        raise ValueError(f"book record says {count} levels but holds {len(levels)}")
    return levels


def _to_fixed(value: Decimal) -> int:
    fixed = int(value.scaleb(_DECIMAL_PLACES))
    if _from_fixed(fixed) != value:
        raise ValueError(f"{value} has more than {_DECIMAL_PLACES} decimal places")
    return fixed


def _from_fixed(value: int) -> Decimal:
    return Decimal(value).scaleb(-_DECIMAL_PLACES)
