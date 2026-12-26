"""The Simulator's C++ matching core: commands in, events out.

Prices and quantities are integers in units of 1e-8, and order IDs are Tape offsets.
"""

from meridian._core import (
    BookSnapshot,
    BookUpdate,
    Command,
    Engine,
    EventBatch,
    FillId,
    OrderAccepted,
    OrderFilled,
    PriceLevel,
    Side,
    SubmitOrder,
    Trade,
)

type Event = OrderAccepted | OrderFilled

__all__ = [
    "BookSnapshot",
    "BookUpdate",
    "Command",
    "Engine",
    "Event",
    "EventBatch",
    "FillId",
    "OrderAccepted",
    "OrderFilled",
    "PriceLevel",
    "Side",
    "SubmitOrder",
    "Trade",
]
