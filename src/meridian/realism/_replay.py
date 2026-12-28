"""Replays a run's Orders: each reaches the Simulator when it reached the Venue."""

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from meridian.backtest import EmptyTapeRangeError
from meridian.backtest.runner import MAX_BOOK_AGE_NS
from meridian.engine import LockstepReplay, OrderAccepted, OrderFilled, QueueModel
from meridian.realism._live_run import Fill, LiveOrder

_NEVER_NS = 2**63 - 1


@dataclass(frozen=True, slots=True)
class Replay:
    queue_model: QueueModel
    fills: Mapping[UUID, tuple[Fill, ...]]
    """The fills of every Order the Simulator took."""
    refused: frozenset[UUID]
    """Orders that found no current book, which a Backtest refuses too."""
    last_record_ns: int
    last_tape_offset: int
    gaps: int
    tape_hash: str
    output_hash: str


def replay_orders(
    tape: str | os.PathLike[str],
    orders: Sequence[LiveOrder],
    queue_model: QueueModel,
    *,
    until_ns: int | None = None,
    until_offset: int | None = None,
) -> Replay:
    """Replay the Tape from the first arrival up to but excluding `until_ns` or `until_offset`.

    An order arrives before the first record stamped at or after its arrival, as one with latency
    does in `run_backtest`. One that would arrive after the last record is in neither `fills` nor
    `refused`. `orders` must be in order of arrival.

    The strategy itself does not run again: it would react to its simulated fills and send other
    Orders, which could not be compared one by one.
    """
    symbols = {order.submit.symbol for order in orders}
    replay = LockstepReplay(
        tape,
        symbols,
        trades=False,
        top_of_book=False,
        from_timestamp_ns=orders[0].arrival_ns,
        until_timestamp_ns=until_ns,
        until_offset=until_offset,
        queue_model=queue_model,
    )
    if replay.next_timestamp_ns is None:
        raise EmptyTapeRangeError("The Tape has no market records from the time of the Orders")
    fills: dict[UUID, list[Fill]] = {}
    ids: dict[int, UUID] = {}
    refused: set[UUID] = set()

    def replay_until(deadline_ns: int) -> None:
        while (update := replay.advance(deadline_ns)) is not None:
            for fill in update.fills:
                fills[ids[fill.order_id]].append(
                    Fill(update.timestamp_ns, fill.price, fill.quantity, is_maker=True)
                )

    for order in orders:
        replay_until(order.arrival_ns)
        if replay.next_timestamp_ns is None:
            break
        if not _has_current_book(replay, order):
            refused.add(order.id)
            continue
        accepted, *events = replay.submit(order.submit)
        if not isinstance(accepted, OrderAccepted):
            raise ValueError(f"the engine did not accept Order {order.id}: {accepted}")
        ids[accepted.order_id] = order.id
        fills[order.id] = []
        for event in events:
            if isinstance(event, OrderFilled):
                # An own order resting on the other side is filled by the same match.
                is_maker = event.order_id != accepted.order_id
                fills[ids[event.order_id]].append(
                    Fill(order.arrival_ns, event.price, event.quantity, is_maker)
                )
    replay_until(_NEVER_NS)
    return Replay(
        queue_model=queue_model,
        fills={order_id: tuple(each) for order_id, each in fills.items()},
        refused=frozenset(refused),
        last_record_ns=replay.last_timestamp_ns,
        last_tape_offset=replay.last_tape_offset,
        gaps=replay.gap_count,
        tape_hash=f"{replay.tape_hash:016x}",
        output_hash=f"{replay.output_hash:016x}",
    )


def _has_current_book(replay: LockstepReplay, order: LiveOrder) -> bool:
    symbol = order.submit.symbol
    book_age_ns = order.arrival_ns - replay.book_timestamp_ns(symbol)
    return replay.is_synced(symbol) and book_age_ns <= MAX_BOOK_AGE_NS
