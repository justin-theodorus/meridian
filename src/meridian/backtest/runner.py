"""Runs a strategy over a Tape range in lockstep with the engine, on one thread (ADR 0003)."""

import dataclasses
import json
import os
import time
from collections import deque
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import polars as pl

from meridian.backtest._pnl import UNITS_PER_ONE, PnlTracker, max_drawdown, sharpe
from meridian.backtest.results import (
    PNL_CURVE_SCHEMA,
    TRADES_SCHEMA,
    BacktestResult,
    BacktestSummary,
)
from meridian.backtest.strategy import Strategy
from meridian.engine import (
    FeeRates,
    LockstepReplay,
    OrderAccepted,
    OrderFilled,
    QueueModel,
    Side,
    SubmitOrder,
)

type TapePosition = int | datetime
"""A Tape offset, or the first record stamped at or after a time."""

DEFAULT_SAMPLE_INTERVAL_NS = 60 * 10**9
# Binance sends book updates every 100 ms, so a book this old means the recorder lost it.
MAX_BOOK_AGE_NS = 5 * 10**9
NO_FEES = FeeRates()
_NEVER_NS = 2**63 - 1
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class EmptyTapeRangeError(ValueError):
    """The Tape range holds no market records of the symbols."""


def run_backtest(
    strategy: Strategy,
    tape: str | os.PathLike[str],
    symbols: Collection[str],
    *,
    start: TapePosition | None = None,
    until: TapePosition | None = None,
    queue_model: QueueModel = QueueModel.PROPORTIONAL,
    fee_rates: FeeRates = NO_FEES,
    latency_ns: int = 0,
    sample_interval_ns: int = DEFAULT_SAMPLE_INTERVAL_NS,
) -> BacktestResult:
    """Replay the symbols' records from `start` up to but excluding `until`.

    The strategy sees each record after the engine has processed it, and without latency its orders
    reach the engine before the next one. P&L is sampled every `sample_interval_ns` of event time,
    marked to the Mid, and added up over the symbols, which must therefore share one Quote asset.

    While a symbol's book is out of sync the strategy still gets its trades, resting orders still
    fill from them, and new orders are refused: they would match liquidity from before the Gap.
    An outage shows on the Tape only once it is over, so new orders are also refused while the
    book is older than `MAX_BOOK_AGE_NS`.

    `queue_model` says how cancels at a resting order's price move its Queue estimate. The
    pessimistic one bounds how much of the result rests on that guess.

    `fee_rates` are charged on every fill in the Quote asset, and P&L is after them.

    `latency_ns` is the event time an order needs to reach the engine. It arrives before the first
    record stamped at or after that moment, meets the book as it is then, and is refused if that
    book is not current. Only orders are delayed: the strategy sees records and fills at once. An
    order that would arrive after the last record never does.

    Pass a fresh strategy to every run, because a strategy keeps its state.
    """
    if sample_interval_ns <= 0:
        raise ValueError("sample_interval_ns must be positive")
    if latency_ns < 0:
        raise ValueError("latency_ns must not be negative")
    check_timer_interval(strategy)
    params = _params(strategy)
    replay = LockstepReplay(
        tape,
        set(symbols),
        trades=strategy.subscription.trades,
        top_of_book=strategy.subscription.top_of_book,
        queue_model=queue_model,
        fee_rates=fee_rates,
        **_tape_range(start, until),
    )
    start_ns = replay.next_timestamp_ns
    if start_ns is None:
        raise EmptyTapeRangeError(
            f"No market records of {', '.join(sorted(symbols))} in the Tape range"
        )
    run = _Run(strategy, replay, sorted(set(symbols)), start_ns, queue_model, fee_rates, latency_ns)
    # After the warm-up, whose records are not counted either.
    started = time.perf_counter()
    run.replay_all(sample_interval_ns, strategy.timer_interval_ns)
    return run.result(params, sample_interval_ns, time.perf_counter() - started)


def check_timer_interval(strategy: Strategy) -> None:
    interval_ns = strategy.timer_interval_ns
    if interval_ns is not None and interval_ns <= 0:
        raise ValueError("timer_interval_ns must be positive")


@dataclasses.dataclass(frozen=True, slots=True)
class _OrderInFlight:
    id: int
    arrival_ns: int
    order: SubmitOrder


class _Run:
    """One Backtest in progress. It is also the `Trading` its strategy is given."""

    def __init__(
        self,
        strategy: Strategy,
        replay: LockstepReplay,
        symbols: list[str],
        start_ns: int,
        queue_model: QueueModel,
        fee_rates: FeeRates,
        latency_ns: int,
    ) -> None:
        self._strategy = strategy
        self._replay = replay
        self._symbols = symbols
        self._now_ns = start_ns
        self._queue_model = queue_model
        self._fee_rates = fee_rates
        self._latency_ns = latency_ns
        # In order of arrival, because the latency never changes.
        self._in_flight: deque[_OrderInFlight] = deque()
        self._last_delayed_id = 0
        # What the strategy calls each open order that arrived late, by the engine's ID.
        self._delayed_ids: dict[int, int] = {}
        self._tracker = PnlTracker()
        self._undelivered: deque[OrderFilled] = deque()
        self._refused_orders = 0
        self._samples: list[tuple[int, int]] = [(start_ns, 0)]
        self._trades: list[tuple[object, ...]] = []

    @property
    def now_ns(self) -> int:
        return self._now_ns

    def submit(self, *, symbol: str, side: Side, price: int, quantity: int) -> int | None:
        order = SubmitOrder(symbol=symbol, side=side, price=price, quantity=quantity)
        # The engine's own rejection would come too late for an order with latency.
        if price <= 0 or quantity <= 0:
            raise ValueError("price and quantity must be positive")
        if not self._has_current_book(symbol):
            self._refused_orders += 1
            return None
        if self._latency_ns == 0:
            return self._match(order)
        self._last_delayed_id += 1
        arrival_ns = self._now_ns + self._latency_ns
        self._in_flight.append(_OrderInFlight(self._last_delayed_id, arrival_ns, order))
        return self._last_delayed_id

    def replay_all(self, sample_interval_ns: int, timer_interval_ns: int | None) -> None:
        strategy, replay = self._strategy, self._replay
        next_sample_ns = self._now_ns + sample_interval_ns
        next_timer_ns = _NEVER_NS if timer_interval_ns is None else self._now_ns + timer_interval_ns
        while True:
            # Worked out for every update, because the strategy may have just sent an order.
            next_arrival_ns = self._in_flight[0].arrival_ns if self._in_flight else _NEVER_NS
            deadline_ns = min(next_sample_ns, next_timer_ns, next_arrival_ns)
            update = replay.advance(deadline_ns)
            if update is not None:
                self._now_ns = update.timestamp_ns
                for fill in update.fills:
                    self._record_fill(fill)
                self._deliver_fills()
                if (tick := update.tick) is not None:
                    strategy.on_tick(tick, self)
                    self._deliver_fills()
                continue
            if replay.next_timestamp_ns is None:
                return
            self._now_ns = deadline_ns
            self._take_arrivals()
            if deadline_ns == next_sample_ns:
                self._samples.append((deadline_ns, self._pnl()))
                next_sample_ns += sample_interval_ns
            if timer_interval_ns is not None and deadline_ns == next_timer_ns:
                strategy.on_timer(self)
                self._deliver_fills()
                next_timer_ns = deadline_ns + timer_interval_ns

    def result(
        self,
        params: dict[str, Any],
        sample_interval_ns: int,
        elapsed_seconds: float,
    ) -> BacktestResult:
        end_ns, final_pnl = self._replay.last_timestamp_ns, self._pnl()
        curve = [sample for sample in self._samples if sample[0] < end_ns] + [(end_ns, final_pnl)]
        return BacktestResult(
            summary=self._summary(params, sample_interval_ns, curve),
            pnl_curve=pl.DataFrame(
                [(timestamp_ns, _decimal(pnl)) for timestamp_ns, pnl in curve],
                schema=PNL_CURVE_SCHEMA,
                orient="row",
            ),
            trades=pl.DataFrame(self._trades, schema=TRADES_SCHEMA, orient="row"),
            elapsed_seconds=elapsed_seconds,
        )

    def _summary(
        self, params: dict[str, Any], sample_interval_ns: int, curve: list[tuple[int, int]]
    ) -> BacktestSummary:
        replay, tracker = self._replay, self._tracker
        end_ns, final_pnl = curve[-1]
        return BacktestSummary(
            strategy=type(self._strategy).__name__,
            params=params,
            symbols=self._symbols,
            start_ns=self._samples[0][0],
            end_ns=end_ns,
            queue_model=self._queue_model.name.lower(),
            maker_fee_rate=_decimal(self._fee_rates.maker),
            taker_fee_rate=_decimal(self._fee_rates.taker),
            latency_ns=self._latency_ns,
            tape_hash=f"{replay.tape_hash:016x}",
            output_hash=f"{replay.output_hash:016x}",
            pnl=_decimal(final_pnl),
            max_drawdown=_decimal(max_drawdown([0, *(pnl for _, pnl in curve)])),
            # Without the curve's last stretch, which is shorter than the others.
            sharpe=sharpe([pnl for _, pnl in self._samples], sample_interval_ns),
            turnover=_decimal(tracker.turnover()),
            fees=_decimal(tracker.fees()),
            fill_ratio=tracker.fill_ratio(),
            orders=tracker.order_count,
            refused_orders=self._refused_orders,
            fills=len(self._trades),
            tape_records=replay.record_count,
            gaps=replay.gap_count,
        )

    def _pnl(self) -> int:
        for symbol in self._symbols:
            self._tracker.mark(self._replay.top_of_book(symbol))
        return self._tracker.pnl()

    def _has_current_book(self, symbol: str) -> bool:
        book_age_ns = self._now_ns - self._replay.book_timestamp_ns(symbol)
        return self._replay.is_synced(symbol) and book_age_ns <= MAX_BOOK_AGE_NS

    def _take_arrivals(self) -> None:
        while self._in_flight and self._in_flight[0].arrival_ns <= self._now_ns:
            arrived = self._in_flight.popleft()
            if self._has_current_book(arrived.order.symbol):
                self._match(arrived.order, delayed_id=arrived.id)
                self._deliver_fills()
            else:
                self._refused_orders += 1
                self._strategy.on_refused(arrived.id, arrived.order, self)
                self._deliver_fills()

    def _match(self, order: SubmitOrder, delayed_id: int | None = None) -> int:
        """Hand the order to the engine and return the engine's ID for it."""
        accepted, *fills = self._replay.submit(order)
        if not isinstance(accepted, OrderAccepted) or accepted.price is None:
            raise ValueError(f"the engine did not accept {order}: {accepted}")
        self._tracker.on_accepted(
            accepted.order_id, price=accepted.price, quantity=accepted.quantity
        )
        if delayed_id is not None:
            self._delayed_ids[accepted.order_id] = delayed_id
        for fill in fills:
            if isinstance(fill, OrderFilled):
                self._record_fill(fill)
        return accepted.order_id

    def _record_fill(self, fill: OrderFilled) -> None:
        self._tracker.on_fill(fill)
        if self._latency_ns:
            fill = self._with_delayed_id(fill)
        self._undelivered.append(fill)
        self._trades.append(
            (
                f"{fill.fill_id.tape_offset}-{fill.fill_id.index}",
                self._now_ns,
                self._replay.last_tape_offset,
                fill.order_id,
                fill.symbol,
                fill.side.name,
                _decimal(fill.price),
                _decimal(fill.quantity),
                _decimal(fill.remaining),
                _decimal(fill.fee),
            )
        )

    def _with_delayed_id(self, fill: OrderFilled) -> OrderFilled:
        order_id = self._delayed_ids[fill.order_id]
        if fill.remaining == 0:
            del self._delayed_ids[fill.order_id]
        return OrderFilled(
            fill_id=fill.fill_id,
            order_id=order_id,
            symbol=fill.symbol,
            side=fill.side,
            price=fill.price,
            quantity=fill.quantity,
            remaining=fill.remaining,
            fee=fill.fee,
        )

    def _deliver_fills(self) -> None:
        while self._undelivered:
            self._strategy.on_fill(self._undelivered.popleft(), self)


def _params(strategy: Strategy) -> dict[str, Any]:
    if not dataclasses.is_dataclass(strategy):
        return {}
    params = {
        field.name: getattr(strategy, field.name)
        for field in dataclasses.fields(strategy)
        if field.init
    }
    # Raises TypeError before the replay for a value the results could not hold.
    json.dumps(params)
    return params


def _tape_range(start: TapePosition | None, until: TapePosition | None) -> dict[str, int]:
    """The range as the keyword arguments `LockstepReplay` takes."""
    seeks = {}
    for name, position in (("from", start), ("until", until)):
        if isinstance(position, datetime):
            if position.tzinfo is None:
                raise ValueError(f"{position} needs a time zone")
            # Whole microseconds, because a float of seconds would round the nanoseconds.
            seeks[f"{name}_timestamp_ns"] = (position - _EPOCH) // timedelta(microseconds=1) * 1000
        elif position is not None:
            seeks[f"{name}_offset"] = position
    return seeks


def _decimal(units: int) -> Decimal:
    return Decimal(units) / UNITS_PER_ONE
