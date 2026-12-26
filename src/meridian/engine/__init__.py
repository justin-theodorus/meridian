"""The Simulator's C++ matching engine: commands in, events out.

Prices and quantities are integers in units of 1e-8, and order IDs are Tape offsets.
"""

from meridian._core import (
    Command,
    Engine,
    EventBatch,
    FillId,
    OrderAccepted,
    OrderFilled,
    Side,
    SubmitOrder,
)

type Event = OrderAccepted | OrderFilled

__all__ = [
    "Command",
    "Engine",
    "Event",
    "EventBatch",
    "FillId",
    "OrderAccepted",
    "OrderFilled",
    "Side",
    "SubmitOrder",
]
