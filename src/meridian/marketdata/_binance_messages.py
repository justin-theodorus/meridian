"""Parsing and validation of raw Binance spot market data messages.

Formats: the diff-depth stream (`<symbol>@depth`), the trade stream (`<symbol>@trade`), either bare
or inside a combined-stream envelope, and the REST depth snapshot (`GET /api/v3/depth`).
Timestamps arrive in milliseconds.
"""

import json
from decimal import Decimal, InvalidOperation

from meridian.marketdata._events import BookSnapshot, BookUpdate, PriceLevel, Side, Trade

_NS_PER_MS = 1_000_000

type _Message = dict[str, object]


class BinanceMessageError(ValueError):
    """A raw message that is not a well-formed Binance message of a kind the normalizer handles."""


def parse_stream_message(raw: str | bytes, receive_ts_ns: int) -> BookUpdate | Trade:
    message = _object(_json(raw), "message")
    if "stream" in message:
        message = _object(message.get("data"), "combined stream data")
    match message.get("e"):
        case "depthUpdate":
            return _book_update(message, receive_ts_ns)
        case "trade":
            return _trade(message, receive_ts_ns)
        case event_type:
            raise BinanceMessageError(f"unsupported event type {event_type!r}")


def parse_snapshot(symbol: str, raw: str | bytes, receive_ts_ns: int) -> BookSnapshot:
    message = _object(_json(raw), "snapshot")
    return BookSnapshot(
        symbol=symbol,
        receive_ts_ns=receive_ts_ns,
        venue_sequence=_non_negative_int(message, "lastUpdateId"),
        levels=_levels(message, bids_key="bids", asks_key="asks"),
    )


def _book_update(message: _Message, receive_ts_ns: int) -> BookUpdate:
    first, last = _non_negative_int(message, "U"), _non_negative_int(message, "u")
    if first > last:
        raise BinanceMessageError(f"first update ID {first} is after final update ID {last}")
    return BookUpdate(
        symbol=_symbol(message),
        exchange_ts_ns=_non_negative_int(message, "E") * _NS_PER_MS,
        receive_ts_ns=receive_ts_ns,
        first_venue_sequence=first,
        last_venue_sequence=last,
        levels=_levels(message, bids_key="b", asks_key="a"),
    )


def _trade(message: _Message, receive_ts_ns: int) -> Trade:
    buyer_is_maker = message.get("m")
    if not isinstance(buyer_is_maker, bool):
        raise BinanceMessageError(f"'m' must be a boolean, got {buyer_is_maker!r}")
    return Trade(
        symbol=_symbol(message),
        exchange_ts_ns=_non_negative_int(message, "T") * _NS_PER_MS,
        receive_ts_ns=receive_ts_ns,
        venue_sequence=_non_negative_int(message, "t"),
        # A maker buyer means the seller crossed the spread.
        side=Side.SELL if buyer_is_maker else Side.BUY,
        price=_price(message.get("p")),
        size=_decimal(message.get("q"), "trade size", allow_zero=False),
    )


def _levels(message: _Message, *, bids_key: str, asks_key: str) -> tuple[PriceLevel, ...]:
    return tuple(
        _level(entry, side)
        for side, key in ((Side.BUY, bids_key), (Side.SELL, asks_key))
        for entry in _list(message.get(key), key)
    )


def _level(entry: object, side: Side) -> PriceLevel:
    match entry:
        case [price, size]:
            return PriceLevel(side, _price(price), _decimal(size, "size", allow_zero=True))
        case _:
            raise BinanceMessageError(f"price level must be a [price, size] pair, got {entry!r}")


def _json(raw: str | bytes) -> object:
    try:
        return json.loads(raw)
    except ValueError as error:
        raise BinanceMessageError(f"not valid JSON: {error}") from error


def _object(value: object, what: str) -> _Message:
    if not isinstance(value, dict):
        raise BinanceMessageError(f"{what} must be a JSON object, got {value!r}")
    return value


def _list(value: object, key: str) -> list[object]:
    if not isinstance(value, list):
        raise BinanceMessageError(f"{key!r} must be a list, got {value!r}")
    return value


def _non_negative_int(message: _Message, key: str) -> int:
    value = message.get(key)
    # bool is a subclass of int, so compare the exact type.
    if type(value) is not int or value < 0:
        raise BinanceMessageError(f"{key!r} must be a non-negative integer, got {value!r}")
    return value


def _symbol(message: _Message) -> str:
    value = message.get("s")
    if not isinstance(value, str) or not value:
        raise BinanceMessageError(f"'s' must be a non-empty symbol, got {value!r}")
    return value


def _price(value: object) -> Decimal:
    return _decimal(value, "price", allow_zero=False)


def _decimal(value: object, what: str, *, allow_zero: bool) -> Decimal:
    if not isinstance(value, str):
        raise BinanceMessageError(f"{what} must be a decimal string, got {value!r}")
    try:
        number = Decimal(value)
    except InvalidOperation as error:
        raise BinanceMessageError(f"{what} {value!r} is not a decimal") from error
    if not number.is_finite() or number < 0 or (number == 0 and not allow_zero):
        raise BinanceMessageError(f"{what} {value!r} is out of range")
    return number
