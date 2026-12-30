"""The arithmetic of a step: latencies, the databases' clock and what broke, if anything did."""

import math
from collections.abc import Mapping, Sequence

from meridian.loadtest._records import RecordedFill, SavedOrder
from meridian.loadtest._results import ClockOffset, Spread, Window
from meridian.loadtest._traffic import Submit

WINDOW_SECONDS = 10


def spread(seconds: Sequence[float]) -> Spread:
    """Percentiles by nearest rank. What never happened is infinite, and shows as None."""
    ordered = sorted(seconds)

    def at(share: float) -> float | None:
        if not ordered:
            return None
        value = ordered[math.ceil(share * len(ordered)) - 1]
        return round(value * 1000, 3) if math.isfinite(value) else None

    return Spread(p50_ms=at(0.5), p90_ms=at(0.9), p99_ms=at(0.99), max_ms=at(1))


def clock_offset(submits: Sequence[Submit]) -> ClockOffset:
    """How far the database's clock is ahead of this machine's.

    The database stamped each Order after it was sent and before it was answered, which leaves a
    narrow range over many Orders. On one machine both read the same clock and zero is in it.
    """
    stamped = [
        (each.created_at - each.answered_at, each.created_at - each.sent_at)
        for each in submits
        if each.created_at is not None and each.answered_at is not None and each.sent_at is not None
    ]
    if not stamped:
        return ClockOffset(ms=0, uncertainty_ms=None)
    lowest = max(at_least for at_least, _ in stamped)
    highest = min(at_most for _, at_most in stamped)
    if lowest <= 0 <= highest:
        return ClockOffset(ms=0, uncertainty_ms=round(max(-lowest, highest) * 1000, 3))
    # The range is the wrong way round if a clock was corrected during the step.
    return ClockOffset(
        ms=round((lowest + highest) / 2 * 1000, 3),
        uncertainty_ms=round(abs(highest - lowest) / 2 * 1000, 3),
    )


def acknowledged_at(
    submits: Sequence[Submit], orders: Mapping[str, SavedOrder], offset: ClockOffset
) -> list[float]:
    """When each Order's acceptance by its Venue was saved, by this machine's clock.

    Infinite for one that never was, a rejected one included.
    """
    return [
        order.acknowledged_at - offset.ms / 1000
        if (order := orders.get(each.idempotency_key)) is not None
        and order.acknowledged_at is not None
        and order.status != "REJECTED"
        else math.inf
        for each in submits
    ]


def fill_delays(
    submits: Sequence[Submit], orders: Mapping[str, SavedOrder], fills: Sequence[RecordedFill]
) -> list[float]:
    """How late each fill of these submits' Orders was recorded."""
    order_ids = {
        order.id for each in submits if (order := orders.get(each.idempotency_key)) is not None
    }
    return [fill.delay_seconds for fill in fills if fill.order_id in order_ids]


def windows(
    submits: Sequence[Submit], acknowledged: Sequence[float], start_at: float, seconds: float
) -> list[Window]:
    """The step cut into stretches, to see when it broke."""
    found = []
    for number in range(math.ceil(seconds / WINDOW_SECONDS)):
        begin = start_at + number * WINDOW_SECONDS
        end = min(begin + WINDOW_SECONDS, start_at + seconds)
        found.append(
            Window(
                from_seconds=number * WINDOW_SECONDS,
                acks_per_second=round(
                    sum(begin <= moment < end for moment in acknowledged) / (end - begin), 1
                ),
                order_to_ack=spread(
                    [
                        moment - each.due_at
                        for each, moment in zip(submits, acknowledged, strict=True)
                        if begin <= each.due_at < end
                    ]
                ),
            )
        )
    return found


def gateway_p99_at_most_ms(
    before: Mapping[float, float], after: Mapping[float, float]
) -> float | None:
    """The upper bound of the bucket that holds the 99th percentile of the gateway's own numbers."""
    counts = {bound: count - before.get(bound, 0) for bound, count in after.items()}
    total = counts.get(math.inf, 0)
    if not total:
        return None
    bound = min(bound for bound, count in counts.items() if count >= 0.99 * total)
    return bound * 1000 if math.isfinite(bound) else None
