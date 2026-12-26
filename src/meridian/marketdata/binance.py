"""Binance spot normalizer: raw messages in, normalized events and Gaps out.

Pure logic with no network, shared by the live recorder and the Tardis importer. Book updates
follow Binance's local order book procedure: hold diff-depth updates until a REST snapshot,
discard those the snapshot already covers, and treat any skipped update ID as a Gap that needs a
fresh snapshot. Trades pass straight through.
"""

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field

from meridian.marketdata._binance_messages import (
    BinanceMessageError,
    parse_snapshot,
    parse_stream_message,
)
from meridian.marketdata._events import BookSnapshot, BookUpdate, Gap, MarketEvent

# Over a minute of 100 ms updates, so any snapshot fetched now still reaches the oldest one held.
_MAX_HELD_UPDATES = 1000

__all__ = ["BinanceMessageError", "BinanceNormalizer", "received_venue_sequence"]


def received_venue_sequence(raw: str | bytes) -> tuple[str, int] | None:
    """Return the symbol and final Venue sequence of a diff-depth message, or None for any other."""
    try:
        message = parse_stream_message(raw, receive_ts_ns=0)
    except BinanceMessageError:
        return None
    if isinstance(message, BookUpdate):
        return message.symbol, message.last_venue_sequence
    return None


@dataclass(slots=True)
class _BookSync:
    """One symbol's position in Binance's book sync procedure.

    received_venue_sequence is the last update received, by this run or an earlier one. A snapshot
    can put the book ahead of it, and updates the snapshot covers still count as a Gap if they never
    arrive. Synced, book_venue_sequence is the book's update ID. Awaiting a snapshot, it is None and
    held keeps the newest of the contiguous updates received since the last Gap, to apply once a
    snapshot lands.
    """

    received_venue_sequence: int | None = None
    book_venue_sequence: int | None = None
    held: deque[BookUpdate] = field(default_factory=lambda: deque(maxlen=_MAX_HELD_UPDATES))

    def receive(self, update: BookUpdate) -> tuple[MarketEvent, ...]:
        previous = self.received_venue_sequence
        if previous is None:
            previous = self.book_venue_sequence
        elif update.last_venue_sequence <= previous:
            return ()
        self.received_venue_sequence = update.last_venue_sequence
        if previous is not None and update.first_venue_sequence > previous + 1:
            self.book_venue_sequence = None
            self.held.clear()
            self.held.append(update)
            return (
                Gap(
                    update.symbol,
                    update.receive_ts_ns,
                    previous + 1,
                    update.first_venue_sequence - 1,
                ),
            )
        if self.book_venue_sequence is None:
            self.held.append(update)
            return ()
        if update.last_venue_sequence <= self.book_venue_sequence:
            return ()
        self.book_venue_sequence = update.last_venue_sequence
        return (update,)

    def resync(self, snapshot: BookSnapshot) -> tuple[MarketEvent, ...]:
        snapshot_venue_sequence = snapshot.venue_sequence
        if (
            self.book_venue_sequence is not None
            and snapshot_venue_sequence < self.book_venue_sequence
        ):
            return ()
        # The snapshot must reach the first held update, or be fetched again. Binance's step 4 also
        # refetches when it ends one before it, but its own apply rule shows nothing is lost.
        if self.held and snapshot_venue_sequence + 1 < self.held[0].first_venue_sequence:
            return ()
        applied = tuple(
            update for update in self.held if update.last_venue_sequence > snapshot_venue_sequence
        )
        self.held.clear()
        self.book_venue_sequence = (
            applied[-1].last_venue_sequence if applied else snapshot_venue_sequence
        )
        return (snapshot, *applied)


class BinanceNormalizer:
    """Normalizes Binance messages; each symbol keeps its own book sync state.

    Keep one instance across reconnects, so updates missed while disconnected become a Gap. To do
    the same across restarts, pass resume_after: per symbol, the Venue sequence of the last book
    update received. Resumed symbols still need a fresh snapshot.
    """

    def __init__(self, resume_after: Mapping[str, int] | None = None) -> None:
        self._books = {
            symbol: _BookSync(received_venue_sequence=venue_sequence)
            for symbol, venue_sequence in (resume_after or {}).items()
        }

    def awaiting_snapshot(self, symbol: str) -> bool:
        """True until a usable snapshot arrives, and again after every Gap."""
        book = self._books.get(symbol)
        return book is None or book.book_venue_sequence is None

    def ready_for_snapshot(self, symbol: str) -> bool:
        """True while a snapshot is needed and updates are held for it to bridge to.

        A snapshot requested earlier could miss updates sent before the stream delivered its first.
        """
        book = self._books.get(symbol)
        return book is not None and book.book_venue_sequence is None and bool(book.held)

    def on_message(self, raw: str | bytes, receive_ts_ns: int) -> tuple[MarketEvent, ...]:
        """Normalize a diff-depth or trade stream message, bare or in a combined-stream envelope.

        Raises BinanceMessageError for anything else, leaving the state unchanged.
        """
        message = parse_stream_message(raw, receive_ts_ns)
        if isinstance(message, BookUpdate):
            return self._book(message.symbol).receive(message)
        return (message,)

    def on_snapshot(
        self, symbol: str, raw: str | bytes, receive_ts_ns: int
    ) -> tuple[MarketEvent, ...]:
        """Normalize a REST depth snapshot for symbol, followed by the held updates it leads to.

        symbol must be spelled as Binance's stream messages spell it, e.g. BTCUSDT, or the snapshot
        would never meet that symbol's updates. Returns nothing if the snapshot cannot be used, so
        the symbol stays awaiting a snapshot. Raises BinanceMessageError for a malformed snapshot.
        """
        if not symbol or symbol != symbol.upper():
            raise ValueError(f"symbol must be an upper-case Binance symbol, got {symbol!r}")
        return self._book(symbol).resync(parse_snapshot(symbol, raw, receive_ts_ns))

    def _book(self, symbol: str) -> _BookSync:
        return self._books.setdefault(symbol, _BookSync())
