"""What became of an Account's Orders at its Venue, rebuilt from the gateway's history."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from uuid import UUID

from meridian.bot import FillMessage, Order, OrderMessage
from meridian.engine import Side, SubmitOrder, TimeInForce

VENUE_RESET_REASON = "venue reset"
_TAKEN = frozenset({"ACCEPTED", "PARTIALLY_FILLED", "FILLED", "EXPIRED"})
_ENDED = frozenset({"CANCELED", "EXPIRED"})
MAX_ANSWER_NS = 2 * 10**9
"""An Order whose answer took longer could have arrived at any time in between."""


@dataclass(frozen=True, slots=True)
class Fill:
    """A fill in either market, in units of 1e-8."""

    at_ns: int
    price: int
    quantity: int
    is_maker: bool | None = None
    """Whether the Order rested before this fill. None if the testnet's is unknown."""


@dataclass(frozen=True, slots=True)
class LiveOrder:
    """An Order that its Venue took. Times are in nanoseconds since the Unix epoch."""

    id: UUID
    submit: SubmitOrder
    submitted_ns: int
    arrival_ns: int
    """The best estimate of when it reached the Venue; see `_arrival_ns`."""
    answered_ns: int
    """When the gateway knew that the Venue had it."""
    ended_ns: int | None
    """When the gateway knew that its unfilled rest was canceled or expired. None if it filled or is
    still open."""
    is_wiped: bool
    """Ended by a Venue reset, at some time before `ended_ns`."""
    fills: tuple[Fill, ...]


@dataclass(frozen=True, slots=True)
class LiveRun:
    orders: tuple[LiveOrder, ...]
    """In order of arrival."""
    not_taken: int
    """Orders that were refused, or that ended before the Venue was known to have them."""
    unknown_arrival: int
    """Orders whose answer from the Venue was lost or late."""
    known_until_ns: int
    """Up to when the history is complete."""


def live_run(
    history: Iterable[OrderMessage | FillMessage],
    known_until_ns: int,
    *,
    start_ns: int | None = None,
    until_ns: int | None = None,
) -> LiveRun:
    """The Orders submitted from `start_ns` up to but excluding `until_ns`, with all their fills."""
    states: dict[UUID, list[Order]] = {}
    fills: dict[UUID, list[Fill]] = {}
    for message in history:
        if isinstance(message, OrderMessage):
            states.setdefault(message.order.id, []).append(message.order)
        else:
            fill = message.fill
            fills.setdefault(fill.order_id, []).append(
                Fill(fill.filled_ns, fill.price, fill.quantity, fill.is_maker)
            )
    in_range = [
        _live_order(changes, fills.get(order_id, []))
        for order_id, changes in states.items()
        if (start_ns is None or changes[0].created_ns >= start_ns)
        and (until_ns is None or changes[0].created_ns < until_ns)
    ]
    taken = [order for order in in_range if order is not None]
    timed = [order for order in taken if order.answered_ns - order.submitted_ns <= MAX_ANSWER_NS]
    return LiveRun(
        orders=tuple(sorted(timed, key=lambda order: order.arrival_ns)),
        not_taken=len(in_range) - len(taken),
        unknown_arrival=len(taken) - len(timed),
        known_until_ns=known_until_ns,
    )


def _live_order(changes: Sequence[Order], fills: Iterable[Fill]) -> LiveOrder | None:
    """None if the Venue is not known to have taken it."""
    answer = next((each for each in changes if each.status in _TAKEN or each.filled_quantity), None)
    if answer is None:
        return None
    first, last = changes[0], changes[-1]
    answered_ns = answer.updated_ns
    ended_ns = last.updated_ns if last.status in _ENDED else None
    in_order = sorted(fills, key=lambda fill: fill.at_ns)
    arrival_ns = _arrival_ns(first.created_ns, answered_ns, in_order)
    return LiveOrder(
        id=first.id,
        submit=SubmitOrder(
            symbol=first.symbol,
            side=Side[first.side],
            price=first.price,
            quantity=first.quantity,
            time_in_force=TimeInForce[first.time_in_force],
        ),
        submitted_ns=first.created_ns,
        arrival_ns=arrival_ns,
        answered_ns=answered_ns,
        ended_ns=ended_ns,
        is_wiped=last.status in _ENDED and last.reason == VENUE_RESET_REASON,
        # The Venue's clock may differ from the gateway's.
        fills=tuple(
            replace(fill, at_ns=max(arrival_ns, min(fill.at_ns, ended_ns or fill.at_ns)))
            for fill in in_order
        ),
    )


def _arrival_ns(submitted_ns: int, answered_ns: int, fills: Sequence[Fill]) -> int:
    """Halfway between the submit and its answer, or the first fill if that was earlier.

    The Venue does not tell the gateway when an order reached it.
    """
    halfway_ns = (submitted_ns + answered_ns) // 2
    first_fill_ns = min((fill.at_ns for fill in fills), default=halfway_ns)
    return max(submitted_ns, min(halfway_ns, first_fill_ns))
