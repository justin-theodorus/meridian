"""The Simulator's C++ matching core: commands in, events out.

Prices and quantities are integers in units of 1e-8, and order IDs are Tape offsets.
"""

from meridian._core import (
    BookSnapshot,
    BookUpdate,
    CancelOrder,
    CancelRejected,
    Command,
    Engine,
    EventBatch,
    FillId,
    LiveEngine,
    LockstepReplay,
    LockstepUpdate,
    OrderAccepted,
    OrderCanceled,
    OrderFilled,
    PriceLevel,
    QueueModel,
    Side,
    SubmitOrder,
    TopOfBookChanged,
    Trade,
)

type Event = OrderAccepted | OrderFilled | TopOfBookChanged | OrderCanceled | CancelRejected

__all__ = [
    "BookSnapshot",
    "BookUpdate",
    "CancelOrder",
    "CancelRejected",
    "Command",
    "Engine",
    "Event",
    "EventBatch",
    "FillId",
    "LiveEngine",
    "LockstepReplay",
    "LockstepUpdate",
    "OrderAccepted",
    "OrderCanceled",
    "OrderFilled",
    "PriceLevel",
    "QueueModel",
    "Side",
    "SubmitOrder",
    "TopOfBookChanged",
    "Trade",
]
