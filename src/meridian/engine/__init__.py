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
    OrderExpired,
    OrderFilled,
    OrderRejected,
    PriceLevel,
    QueueModel,
    RejectReason,
    Side,
    SubmitOrder,
    TimeInForce,
    TopOfBookChanged,
    Trade,
)

type Event = (
    OrderAccepted
    | OrderFilled
    | TopOfBookChanged
    | OrderCanceled
    | CancelRejected
    | OrderExpired
    | OrderRejected
)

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
    "OrderExpired",
    "OrderFilled",
    "OrderRejected",
    "PriceLevel",
    "QueueModel",
    "RejectReason",
    "Side",
    "SubmitOrder",
    "TimeInForce",
    "TopOfBookChanged",
    "Trade",
]
