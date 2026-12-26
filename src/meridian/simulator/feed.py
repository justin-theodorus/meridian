import logging
from collections.abc import Callable, Collection

from meridian.marketdata import BinanceMessageError, BinanceNormalizer, Gap, MarketEvent
from meridian.simulator.core import Simulator

logger = logging.getLogger(__name__)


class SimulatorFeed:
    """Passes Binance's live messages to the Simulator as normalized events.

    Unlike the recorder it keeps no raw messages: the recorder's Tape is the one to normalize again.
    """

    def __init__(self, simulator: Simulator, symbols: Collection[str]) -> None:
        self._simulator = simulator
        self._symbols = tuple(symbols)
        # The orders on the Tape meet no market data until the first snapshot, so what was missed
        # while the Simulator was down needs no Gap.
        self._normalizer = BinanceNormalizer()

    def on_message(self, raw: bytes, receive_ts_ns: int) -> None:
        self._append(lambda: self._normalizer.on_message(raw, receive_ts_ns), receive_ts_ns)

    def on_snapshot(self, symbol: str, raw: bytes, receive_ts_ns: int) -> bool:
        return self._append(
            lambda: self._normalizer.on_snapshot(symbol, raw, receive_ts_ns), receive_ts_ns
        )

    def on_disconnect(self) -> None:
        self._simulator.suspend_books()

    def symbols_to_resync(self) -> tuple[str, ...]:
        return tuple(s for s in self._symbols if self._normalizer.ready_for_snapshot(s))

    def _append(self, normalize: Callable[[], tuple[MarketEvent, ...]], receive_ts_ns: int) -> bool:
        try:
            events = normalize()
        except BinanceMessageError as error:
            logger.warning("Ignored a message: %s", error)
            return False
        for event in events:
            if isinstance(event, Gap):
                logger.warning(
                    "Gap in %s: Venue sequences %d to %d",
                    event.symbol,
                    event.first_venue_sequence,
                    event.last_venue_sequence,
                )
        self._simulator.append_market(events, receive_ts_ns)
        return bool(events)
