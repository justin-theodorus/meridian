"""What the recorder measures. Only `python -m meridian.recorder` imports this, so that programs
that share the recorder's code need no metrics library and serve no metrics of the recorder's.
"""

from collections.abc import Collection, Sequence

from prometheus_client import Counter, Histogram

from meridian.marketdata import BookUpdate, Gap, MarketEvent, Trade

MESSAGES = Counter(
    "meridian_recorder_messages", "Stream messages received, whether or not they could be used"
)
GAPS = Counter("meridian_recorder_gaps", "Gaps found", ["symbol"])
RECONNECTS = Counter(
    "meridian_recorder_reconnects",
    "Times the stream was lost or could not be opened, each followed by another attempt",
)
LAG = Histogram(
    "meridian_recorder_lag_seconds",
    "Time from the exchange's timestamp on a trade or book update until it was received",
    ["symbol"],
    buckets=(
        *(0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.15, 0.25, 0.5),
        *(1, 2.5, 5, 10, 30, 60),
    ),
)


class RecorderMetrics:
    """Counts what a `Recording` reports to its observer."""

    def __init__(self, symbols: Collection[str]) -> None:
        # From zero, because a rate cannot show the first increase of a series that appears with it.
        for symbol in symbols:
            GAPS.labels(symbol)
            LAG.labels(symbol)

    def on_message(self) -> None:
        MESSAGES.inc()

    def on_events(self, events: Sequence[MarketEvent]) -> None:
        for event in events:
            match event:
                case Gap(symbol=symbol):
                    GAPS.labels(symbol).inc()
                case BookUpdate() | Trade():
                    lag_ns = event.receive_ts_ns - event.exchange_ts_ns
                    # Negative when this machine's clock is behind the exchange's.
                    LAG.labels(event.symbol).observe(max(lag_ns, 0) / 1e9)

    def on_disconnect(self) -> None:
        RECONNECTS.inc()
