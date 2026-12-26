"""How order commands and the Queue model are laid out in Tape records.

As with market data (see `meridian.marketdata.tape_codec`), a layout never changes: a new one gets
a new record type. The record's Tape offset is the order's ID in the engine. Everything is
little-endian and packed, and a text is its length as u8, then its UTF-8 bytes:

    256 submit           Account ID (16 bytes), Venue client order ID text, symbol text, side u8,
                         order type u8, time in force u8, price i64, quantity i64
    257 cancel           symbol text, the order's Tape offset u64
    258 Queue model      model u8

Side is 1 for BUY and 2 for SELL, the order type 1 for LIMIT and 2 for MARKET, and the time in force
1 for GTC and 2 for IOC. Prices and quantities are whole multiples of 0.00000001. The price of a
market order is 0.

The Queue model is 1 for proportional and 2 for pessimistic. Its record is the first of a Tape or
not on it at all, which means proportional.
"""

import struct
from dataclasses import dataclass
from enum import IntEnum
from uuid import UUID

from meridian.engine import QueueModel, TimeInForce
from meridian.marketdata import Side

QUEUE_MODEL_RECORD_TYPE = 258


class OrderRecordType(IntEnum):
    SUBMIT = 256
    CANCEL = 257


@dataclass(frozen=True, slots=True)
class SubmitCommand:
    """Price and quantity are in units of 1e-8. A market order has no price and must be IOC."""

    account_id: UUID
    venue_client_order_id: str
    symbol: str
    side: Side
    price: int | None
    quantity: int
    time_in_force: TimeInForce = TimeInForce.GTC


@dataclass(frozen=True, slots=True)
class CancelCommand:
    symbol: str
    order_id: int


type OrderCommand = SubmitCommand | CancelCommand

_SUBMIT_TAIL = struct.Struct("<BBBqq")
_ORDER_ID = struct.Struct("<Q")
_ACCOUNT_ID_SIZE = 16
_LIMIT = 1
_MARKET = 2
_TIME_IN_FORCE_CODES = {TimeInForce.GTC: 1, TimeInForce.IOC: 2}
_SIDE_CODES = {Side.BUY: 1, Side.SELL: 2}
_QUEUE_MODEL_CODES = {QueueModel.PROPORTIONAL: 1, QueueModel.PESSIMISTIC: 2}
_SIDES = {code: side for side, code in _SIDE_CODES.items()}
_TIMES_IN_FORCE = {code: value for value, code in _TIME_IN_FORCE_CODES.items()}


def encode_order_command(command: OrderCommand) -> tuple[OrderRecordType, bytes]:
    match command:
        case SubmitCommand():
            return OrderRecordType.SUBMIT, b"".join(
                (
                    command.account_id.bytes,
                    _text(command.venue_client_order_id),
                    _text(command.symbol),
                    _SUBMIT_TAIL.pack(
                        _SIDE_CODES[command.side],
                        _MARKET if command.price is None else _LIMIT,
                        _TIME_IN_FORCE_CODES[command.time_in_force],
                        command.price or 0,
                        command.quantity,
                    ),
                )
            )
        case CancelCommand():
            return OrderRecordType.CANCEL, _text(command.symbol) + _ORDER_ID.pack(command.order_id)


def decode_order_command(record_type: int, payload: bytes) -> OrderCommand:
    """Rebuild what `encode_order_command` was given. Raises ValueError for anything else."""
    try:
        match OrderRecordType(record_type):
            case OrderRecordType.SUBMIT:
                client_order_id, position = _read_text(payload, _ACCOUNT_ID_SIZE)
                symbol, position = _read_text(payload, position)
                side, order_type, time_in_force, price, quantity = _SUBMIT_TAIL.unpack(
                    payload[position:]
                )
                if order_type not in (_LIMIT, _MARKET):
                    raise KeyError(order_type)
                return SubmitCommand(
                    account_id=UUID(bytes=payload[:_ACCOUNT_ID_SIZE]),
                    venue_client_order_id=client_order_id,
                    symbol=symbol,
                    side=_SIDES[side],
                    price=None if order_type == _MARKET else price,
                    quantity=quantity,
                    time_in_force=_TIMES_IN_FORCE[time_in_force],
                )
            case OrderRecordType.CANCEL:
                symbol, position = _read_text(payload, 0)
                return CancelCommand(symbol, *_ORDER_ID.unpack(payload[position:]))
    except (struct.error, KeyError, IndexError) as error:
        raise ValueError(f"malformed payload for record type {record_type}: {error}") from error


def encode_queue_model(queue_model: QueueModel) -> tuple[int, bytes]:
    return QUEUE_MODEL_RECORD_TYPE, bytes((_QUEUE_MODEL_CODES[queue_model],))


def _text(value: str) -> bytes:
    encoded = value.encode()
    return bytes((len(encoded),)) + encoded


def _read_text(payload: bytes, start: int) -> tuple[str, int]:
    end = start + 1 + payload[start]
    return payload[start + 1 : end].decode(), end
