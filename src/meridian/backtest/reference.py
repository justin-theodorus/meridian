"""A simple market maker that exercises every part of the strategy interface, not an edge."""

from collections import defaultdict
from dataclasses import dataclass, field

from meridian.backtest.strategy import Strategy, Tick, Trading
from meridian.engine import OrderFilled, Side, SubmitOrder, TopOfBookChanged


@dataclass
class JoinBestPrices(Strategy):
    """On every timer, joins the best bid with a buy and the best ask with a sell.

    A side is left out while its Exposure, the position plus open orders on that side, would pass
    `max_exposure`. Quantities are in units of 1e-8.
    """

    order_quantity: int = 1_000_000
    max_exposure: int = 10_000_000
    timer_interval_ns: int | None = 10_000_000_000
    _best: dict[str, TopOfBookChanged] = field(default_factory=dict, init=False, repr=False)
    _position: defaultdict[str, int] = field(
        default_factory=lambda: defaultdict(int), init=False, repr=False
    )
    _open: defaultdict[tuple[str, Side], int] = field(
        default_factory=lambda: defaultdict(int), init=False, repr=False
    )

    def __post_init__(self) -> None:
        if self.order_quantity <= 0:
            raise ValueError("order_quantity must be positive")

    def on_tick(self, tick: Tick, trading: Trading) -> None:
        if isinstance(tick, TopOfBookChanged):
            self._best[tick.symbol] = tick

    def on_fill(self, fill: OrderFilled, trading: Trading) -> None:
        self._open[fill.symbol, fill.side] -= fill.quantity
        self._position[fill.symbol] += fill.quantity if fill.side is Side.BUY else -fill.quantity

    def on_refused(self, order_id: int, order: SubmitOrder, trading: Trading) -> None:
        self._open[order.symbol, order.side] -= order.quantity

    def on_timer(self, trading: Trading) -> None:
        for symbol, best in self._best.items():
            if best.bid is not None:
                self._join(symbol, Side.BUY, best.bid.price, trading)
            if best.ask is not None:
                self._join(symbol, Side.SELL, best.ask.price, trading)

    def _join(self, symbol: str, side: Side, price: int, trading: Trading) -> None:
        position = self._position[symbol] if side is Side.BUY else -self._position[symbol]
        if position + self._open[symbol, side] + self.order_quantity > self.max_exposure:
            return
        order_id = trading.submit(
            symbol=symbol, side=side, price=price, quantity=self.order_quantity
        )
        if order_id is not None:
            self._open[symbol, side] += self.order_quantity
