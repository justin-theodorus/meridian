"""Writing short Tapes of normalized market events."""

from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

from meridian.marketdata import (
    BookSnapshot,
    BookUpdate,
    Gap,
    MarketRecord,
    PriceLevel,
    Side,
    Trade,
    encode_market_record,
)
from meridian.tape import TapeWriter

BTC = "BTCUSDT"
ETH = "ETHUSDT"


def bid(price: str, size: str) -> PriceLevel:
    return PriceLevel(Side.BUY, Decimal(price), Decimal(size))


def ask(price: str, size: str) -> PriceLevel:
    return PriceLevel(Side.SELL, Decimal(price), Decimal(size))


def snapshot(*levels: PriceLevel, symbol: str = BTC) -> BookSnapshot:
    return BookSnapshot(symbol, 0, 1, levels)


def update(*levels: PriceLevel, symbol: str = BTC) -> BookUpdate:
    return BookUpdate(symbol, 0, 0, 2, 2, levels)


def trade(aggressor: Side, price: str, size: str, symbol: str = BTC) -> Trade:
    return Trade(symbol, 0, 0, 1, aggressor, Decimal(price), Decimal(size))


def gap(symbol: str = BTC) -> Gap:
    return Gap(symbol, 0, 3, 9)


def write_market_tape(
    directory: Path, records: Sequence[tuple[int, MarketRecord]], *, segment_bytes: int = 1 << 20
) -> Path:
    """Append each record at its timestamp; its position in `records` is its Tape offset."""
    with TapeWriter(directory, segment_bytes=segment_bytes) as writer:
        for timestamp_ns, record in records:
            record_type, payload = encode_market_record(record)
            writer.append(timestamp_ns=timestamp_ns, record_type=record_type, payload=payload)
    return directory
