"""Raw messages and normalized events survive the Tape unchanged, in a layout fixed forever."""

import struct
from decimal import Decimal
from pathlib import Path

import pytest

from meridian.marketdata import (
    BookSnapshot,
    BookUpdate,
    Gap,
    MarketRecord,
    PriceLevel,
    RawMessage,
    RawSnapshot,
    Side,
    Trade,
    decode_market_record,
    encode_market_record,
    market_record_symbol,
)
from meridian.tape import TapeWriter, read_tape

LEVELS = (
    PriceLevel(Side.BUY, Decimal("100.12"), Decimal("0.00000001")),
    PriceLevel(Side.SELL, Decimal("101"), Decimal("0")),
)
TRADE = Trade("BTCUSDT", 5, 6, 7, Side.SELL, Decimal("65000.01"), Decimal("0.5"))

RECORDS: list[MarketRecord] = [
    RawMessage(6, b'{"e": "trade", "s": "\xff"}'),
    RawSnapshot("ETHUSDT", 6, b'{"lastUpdateId": 1}'),
    BookSnapshot("BTCUSDT", 6, 2**63, LEVELS),
    BookSnapshot("BTCUSDT", 6, 1, ()),
    BookUpdate("BTCUSDT", 5, 6, 10, 12, LEVELS),
    TRADE,
    Gap("BTCUSDT", 6, 13, 19),
]


def test_every_kind_of_record_reads_back_from_the_tape_as_written(tmp_path: Path) -> None:
    with TapeWriter(tmp_path) as writer:
        for record in RECORDS:
            writer.append(record.receive_ts_ns, *encode_market_record(record))

    read_back = [decode_market_record(r.record_type, r.payload) for r in read_tape(tmp_path)]

    assert read_back == RECORDS


def test_symbol_is_read_without_decoding_the_record() -> None:
    symbols = [market_record_symbol(encode_market_record(record)[1]) for record in RECORDS]

    assert symbols == ["" if isinstance(r, RawMessage) else r.symbol for r in RECORDS]


@pytest.mark.parametrize("payload", [b"", struct.pack("<qB3s", 6, 7, b"BTC")])
def test_payload_without_its_whole_symbol_raises_value_error(payload: bytes) -> None:
    with pytest.raises(ValueError, match="market record payload"):
        market_record_symbol(payload)


def test_trade_layout_matches_the_documented_bytes() -> None:
    record_type, payload = encode_market_record(TRADE)

    assert record_type == 18
    assert payload == struct.pack(
        "<qB7sqQBqq", 6, 7, b"BTCUSDT", 5, 7, 2, 6_500_001_000_000, 50_000_000
    )


def test_book_update_layout_matches_the_documented_bytes() -> None:
    record_type, payload = encode_market_record(BookUpdate("BTCUSDT", 5, 6, 10, 12, LEVELS))

    assert record_type == 17
    assert payload == struct.pack(
        "<qB7sqQQIBqqBqq",
        *(6, 7, b"BTCUSDT", 5, 10, 12, 2),
        *(1, 10_012_000_000, 1),
        *(2, 10_100_000_000, 0),
    )


@pytest.mark.parametrize(
    "price",
    [
        pytest.param("0.000000001", id="too-precise"),
        pytest.param("100000000000", id="too-large"),
    ],
)
def test_price_that_does_not_fit_raises_instead_of_rounding(price: str) -> None:
    trade = Trade("BTCUSDT", 5, 6, 7, Side.BUY, Decimal(price), Decimal("1"))

    with pytest.raises(ValueError, match=r"decimal places|does not fit"):
        encode_market_record(trade)


@pytest.mark.parametrize(
    ("record_type", "payload"),
    [
        pytest.param(999, b"", id="unknown-type"),
        pytest.param(18, encode_market_record(TRADE)[1][:-1], id="short-trade"),
        pytest.param(18, b"", id="empty"),
        pytest.param(17, encode_market_record(RECORDS[4])[1][:-17], id="missing-level"),
    ],
)
def test_malformed_payload_raises_value_error(record_type: int, payload: bytes) -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        decode_market_record(record_type, payload)
