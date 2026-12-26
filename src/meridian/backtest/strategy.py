"""What a strategy is: a class that reacts to ticks, its own fills and a timer.

The same class runs in a Backtest (`run_backtest`) and live as a Bot (`meridian.bot.run_bot`).
"""

from dataclasses import dataclass
from typing import Protocol

from meridian.engine import OrderFilled, Side, SubmitOrder, TopOfBookChanged, Trade

type Tick = Trade | TopOfBookChanged


@dataclass(frozen=True, slots=True)
class Subscription:
    """The kinds of tick `Strategy.on_tick` is called for. Fewer make a Backtest faster."""

    trades: bool = True
    top_of_book: bool = True


class Trading(Protocol):
    """What a strategy can see and do from inside its callbacks."""

    @property
    def now_ns(self) -> int:
        """Event time in nanoseconds since the Unix epoch.

        In a Backtest it comes from the Tape, never the wall clock. In a Bot it is when the event
        being handled was received, or when the timer was due.
        """

    def submit(self, *, symbol: str, side: Side, price: int, quantity: int) -> int | None:
        """Submit a limit order that rests until filled and return its order ID.

        Price and quantity are in units of 1e-8. Returns None when the order is refused because
        the symbol's book is not current: before its first snapshot, from a Gap to the next one,
        and while it has had no update for some seconds. A Bot's order is also refused, with the
        same None, by a risk limit, a Kill switch, the submit limit or the Venue.
        Raises ValueError when the price or quantity is not positive.

        Fills arrive through `Strategy.on_fill`, always after the calling callback returns.

        In a Backtest with latency the order reaches the engine later, so the ID does not say that
        it was taken. One that finds no current book on arrival goes to `Strategy.on_refused`.
        """


class Strategy:
    """Base class of every strategy. Override the callbacks you need.

    A strategy must be deterministic: take the time from `trading.now_ns` and seed any random
    numbers. Make it a dataclass to have its init fields, which
    must be JSON values, recorded as the Backtest's parameters.
    """

    subscription: Subscription = Subscription()
    timer_interval_ns: int | None = None
    """How often `on_timer` is called in event time, counted from the first record."""

    def on_tick(self, tick: Tick, trading: Trading) -> None:
        """A subscribed trade or top-of-book change. Fills it caused were delivered before it."""

    def on_fill(self, fill: OrderFilled, trading: Trading) -> None:
        """One of the strategy's own orders was filled, in part or in full.

        `fill.fee` is in the symbol's Quote asset. A Bot's is 0 when the Venue charged the fee in
        another Asset, because that has no exact value in the Quote asset.
        """

    def on_refused(self, order_id: int, order: SubmitOrder, trading: Trading) -> None:
        """An order that `submit` gave an ID was refused on arrival, so it is not open.

        Only a Backtest with latency calls this, because a Bot's `submit` waits for the answer.
        """

    def on_timer(self, trading: Trading) -> None:
        """The timer interval has passed, and every earlier Tape record has been delivered."""
