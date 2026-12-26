import logging
from enum import StrEnum
from uuid import UUID

logger = logging.getLogger(__name__)


class OrderStatus(StrEnum):
    PENDING_SEND = "PENDING_SEND"
    ACCEPTED = "ACCEPTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    PENDING_CANCEL = "PENDING_CANCEL"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    EXPIRED = "EXPIRED"
    REJECTED = "REJECTED"


_ENDS_AT_VENUE = frozenset({OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.EXPIRED})
FINAL_STATUSES = _ENDS_AT_VENUE | {OrderStatus.REJECTED}

# A status that lists itself may repeat: another partial fill, or another cancel request.
_NEXT: dict[OrderStatus, frozenset[OrderStatus]] = {
    # The Venue's updates can overtake its acknowledgement, so everything can follow directly.
    OrderStatus.PENDING_SEND: _ENDS_AT_VENUE
    | {
        OrderStatus.ACCEPTED,
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.PENDING_CANCEL,
        OrderStatus.REJECTED,
    },
    OrderStatus.ACCEPTED: _ENDS_AT_VENUE
    | {OrderStatus.PARTIALLY_FILLED, OrderStatus.PENDING_CANCEL},
    OrderStatus.PARTIALLY_FILLED: _ENDS_AT_VENUE
    | {OrderStatus.PARTIALLY_FILLED, OrderStatus.PENDING_CANCEL},
    # REJECTED: the cancel was requested while the submit was still on its way to the Venue.
    OrderStatus.PENDING_CANCEL: _ENDS_AT_VENUE | {OrderStatus.PENDING_CANCEL, OrderStatus.REJECTED},
    OrderStatus.FILLED: frozenset(),
    OrderStatus.CANCELED: frozenset(),
    OrderStatus.EXPIRED: frozenset(),
    OrderStatus.REJECTED: frozenset(),
}


class IllegalTransitionError(Exception):
    def __init__(self, order_id: UUID, current: OrderStatus, target: OrderStatus) -> None:
        super().__init__(f"Order {order_id} cannot go from {current} to {target}")


def check_transition(order_id: UUID, current: OrderStatus, target: OrderStatus) -> None:
    """Raise and log unless an Order may move from `current` to `target`."""
    if target not in _NEXT[current]:
        error = IllegalTransitionError(order_id, current, target)
        logger.warning("Illegal transition rejected: %s", error)
        raise error
