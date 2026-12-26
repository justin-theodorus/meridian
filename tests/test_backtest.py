"""Backtests through `run_backtest`, on short Tapes whose outcome can be worked out by hand."""

import random
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import polars as pl
import pytest
from market_tape import BTC, ETH, ask, bid, gap, snapshot, trade, update, write_market_tape

from meridian.backtest import (
    BacktestResult,
    EmptyTapeRangeError,
    JoinBestPrices,
    Strategy,
    Subscription,
    Tick,
    Trading,
    run_backtest,
)
from meridian.engine import (
    FeeRates,
    OrderFilled,
    QueueModel,
    Side,
    SubmitOrder,
    TopOfBookChanged,
    Trade,
)
from meridian.marketdata import MarketRecord
from meridian.marketdata import Side as MarketSide

ONE = 10**8
SECOND = 10**9
BUY, SELL = MarketSide.BUY, MarketSide.SELL

type Action = Callable[[Trading], object]


def buy(price: int, quantity: int = 1, symbol: str = BTC) -> Action:
    return lambda trading: trading.submit(
        symbol=symbol, side=Side.BUY, price=price * ONE, quantity=quantity * ONE
    )


def sell(price: int, quantity: int = 1, symbol: str = BTC) -> Action:
    return lambda trading: trading.submit(
        symbol=symbol, side=Side.SELL, price=price * ONE, quantity=quantity * ONE
    )


class Script(Strategy):
    """Runs an action at the ticks it is given one for, counted from 0, and logs every call."""

    def __init__(self, actions: dict[int, Action] | None = None) -> None:
        self.actions = actions or {}
        self.ticks: list[Tick] = []
        self.returned: list[object] = []
        self.calls: list[tuple[str, int]] = []
        self.fills: list[OrderFilled] = []
        self.refused: list[int] = []

    def on_tick(self, tick: Tick, trading: Trading) -> None:
        self.calls.append((type(tick).__name__, trading.now_ns))
        action = self.actions.get(len(self.ticks))
        self.ticks.append(tick)
        if action is not None:
            self.returned.append(action(trading))

    def on_fill(self, fill: OrderFilled, trading: Trading) -> None:
        self.calls.append(("fill", trading.now_ns))
        self.fills.append(fill)

    def on_refused(self, order_id: int, order: SubmitOrder, trading: Trading) -> None:
        self.refused.append(order_id)

    def on_timer(self, trading: Trading) -> None:
        self.calls.append(("timer", trading.now_ns))


def random_session(seed: int, count: int) -> list[tuple[int, MarketRecord]]:
    """Two symbols whose books and trades wander around 100, with a Gap in each."""
    choose = random.Random(seed)
    records: list[tuple[int, MarketRecord]] = [
        (0, snapshot(bid("99", "5"), ask("101", "5"), symbol=symbol)) for symbol in (BTC, ETH)
    ]
    for i in range(1, count):
        symbol = choose.choice((BTC, ETH))
        size = str(choose.randint(0, 6))
        if i % (count // 2) in (0, 1):
            symbol = (BTC, ETH)[i % 2]
            records.append((i * SECOND, gap(symbol)))
            fresh = snapshot(bid("99", "4"), ask("101", "4"), symbol=symbol)
            records.append((i * SECOND, fresh))
        elif choose.random() < 0.5:
            side = choose.choice((BUY, SELL))
            price = str(choose.randint(98, 102))
            records.append((i * SECOND, trade(side, price, str(choose.randint(1, 9)), symbol)))
        else:
            level = choose.choice(
                (bid(str(choose.randint(97, 99)), size), ask(str(choose.randint(101, 103)), size))
            )
            records.append((i * SECOND, update(level, symbol=symbol)))
    return records


def test_an_order_meets_the_book_as_the_last_record_left_it(tmp_path: Path) -> None:
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (10, snapshot(bid("99", "5"), ask("101", "5"))),
            (20, update(ask("101", "0"), ask("105", "5"))),
        ],
    )

    before = run_backtest(Script({0: buy(101)}), tape, [BTC])
    after = run_backtest(Script({1: buy(101)}), tape, [BTC])

    assert before.trades.rows(named=True) == [
        {
            "fill_id": "2-0",
            "timestamp": datetime(1970, 1, 1, tzinfo=UTC),
            "tape_offset": 0,
            "order_id": 2,
            "symbol": BTC,
            "side": "BUY",
            "price": Decimal(101),
            "quantity": Decimal(1),
            "remaining": Decimal(0),
            "fee": Decimal(0),
        }
    ]
    assert before.trades["timestamp"].dt.epoch("ns").to_list() == [10]
    assert after.trades.is_empty()


def test_a_resting_order_is_filled_by_a_later_trade(tmp_path: Path) -> None:
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (10, snapshot(bid("100", "2"), ask("101", "5"))),
            (20, trade(SELL, "100", "2")),
            (30, trade(SELL, "100", "1")),
        ],
    )
    strategy = Script({0: buy(100, 3)})

    result = run_backtest(strategy, tape, [BTC])

    # Two were ahead in the queue, so only the last trade reaches the order.
    assert result.trades.select("tape_offset", "quantity", "remaining").rows() == [
        (2, Decimal(1), Decimal(2))
    ]
    assert result.summary.fill_ratio == pytest.approx(1 / 3)
    assert strategy.calls == [
        ("TopOfBookChanged", 10),
        ("Trade", 20),
        ("fill", 30),
        ("Trade", 30),
    ]


def test_the_pessimistic_queue_model_ignores_cancels(tmp_path: Path) -> None:
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (10, snapshot(bid("100", "4"), ask("101", "5"))),
            (20, update(bid("100", "1"))),
            (30, trade(SELL, "100", "2")),
        ],
    )

    default = run_backtest(Script({0: buy(100)}), tape, [BTC])
    pessimistic = run_backtest(
        Script({0: buy(100)}), tape, [BTC], queue_model=QueueModel.PESSIMISTIC
    )

    assert (default.summary.queue_model, default.summary.fills) == ("proportional", 1)
    assert (pessimistic.summary.queue_model, pessimistic.summary.fills) == ("pessimistic", 0)


def test_ticks_are_trades_and_top_of_book_changes_by_default(tmp_path: Path) -> None:
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (10, snapshot(bid("99", "5"), ask("101", "5"))),
            (20, update(bid("98", "5"))),
            (30, trade(BUY, "101", "2")),
            (40, update(ask("101", "3"))),
            (50, trade(BUY, "11", "1", ETH)),
        ],
    )

    strategy = Script()
    run_backtest(strategy, tape, [BTC])

    first, second, third = strategy.ticks
    assert isinstance(first, TopOfBookChanged)
    assert isinstance(second, Trade)
    assert (second.price, second.size, second.aggressor) == (101 * ONE, 2 * ONE, Side.BUY)
    assert isinstance(third, TopOfBookChanged)
    assert third.bid is not None
    assert third.ask is not None
    assert (third.bid.price, third.ask.size) == (99 * ONE, 3 * ONE)


@pytest.mark.parametrize(
    ("subscription", "expected"),
    [
        (Subscription(top_of_book=False), ["Trade", "fill", "Trade"]),
        (Subscription(trades=False), ["TopOfBookChanged", "fill"]),
        (Subscription(trades=False, top_of_book=False), []),
    ],
)
def test_a_strategy_gets_only_the_ticks_it_subscribes_to_but_every_fill(
    tmp_path: Path, subscription: Subscription, expected: list[str]
) -> None:
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (10, snapshot(ask("101", "5"))),
            (20, trade(BUY, "101", "1")),
            (30, trade(SELL, "99", "1")),
        ],
    )
    strategy = Script({0: buy(100)})
    strategy.subscription = subscription

    run_backtest(strategy, tape, [BTC])

    assert [name for name, _ in strategy.calls] == expected


def test_the_timer_runs_in_event_time_before_the_record_that_reaches_it(tmp_path: Path) -> None:
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (100, snapshot(bid("99", "5"))),
            (109, trade(BUY, "101", "1")),
            (110, trade(BUY, "101", "1")),
            (135, trade(BUY, "101", "1")),
        ],
    )
    strategy = Script()
    strategy.timer_interval_ns = 10

    run_backtest(strategy, tape, [BTC])

    assert strategy.calls == [
        ("TopOfBookChanged", 100),
        ("Trade", 109),
        ("timer", 110),
        ("Trade", 110),
        ("timer", 120),
        ("timer", 130),
        ("Trade", 135),
    ]


def test_a_fill_is_delivered_after_the_callback_that_caused_it(tmp_path: Path) -> None:
    tape = write_market_tape(tmp_path / "tape", [(10, snapshot(ask("101", "5")))])

    class BuysAgainOnFill(Script):
        def on_fill(self, fill: OrderFilled, trading: Trading) -> None:
            super().on_fill(fill, trading)
            assert fill.order_id in self.returned
            if len(self.returned) < 3:
                self.returned.append(buy(101)(trading))

    strategy = BuysAgainOnFill({0: buy(101)})
    result = run_backtest(strategy, tape, [BTC])

    assert strategy.returned == [2, 3, 4]
    assert result.summary.fills == 3


def test_new_orders_are_refused_from_a_gap_to_the_next_snapshot(tmp_path: Path) -> None:
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (10, trade(BUY, "101", "1")),
            (20, snapshot(bid("99", "5"), ask("101", "5"))),
            (30, gap(ETH)),
            (40, gap()),
            (50, update(ask("101", "0"))),
            (60, trade(BUY, "101", "1")),
            (70, snapshot(bid("99", "5"), ask("104", "5"))),
        ],
    )
    # Before the first snapshot, with a book, in the Gap, and after it.
    strategy = Script({tick: buy(101) for tick in range(4)})

    result = run_backtest(strategy, tape, [BTC])

    assert strategy.returned == [None, 3, None, 6]
    assert result.summary.refused_orders == 2
    assert result.summary.orders == 2
    assert result.summary.gaps == 1
    # The last order finds the best ask at 104, so only the one before the Gap filled.
    assert result.trades["order_id"].to_list() == [3]


def test_a_resting_order_still_fills_from_trades_during_a_gap(tmp_path: Path) -> None:
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (10, snapshot(bid("100", "5"), ask("101", "5"))),
            (20, gap()),
            (30, trade(SELL, "99", "1")),
        ],
    )

    result = run_backtest(Script({0: buy(100)}), tape, [BTC])

    assert result.trades.select("tape_offset", "price").rows() == [(2, Decimal(100))]


def test_new_orders_are_refused_once_an_outage_has_aged_the_book(tmp_path: Path) -> None:
    class BuysOnTimer(Script):
        timer_interval_ns = 2 * SECOND

        def on_timer(self, trading: Trading) -> None:
            self.returned.append((trading.now_ns // SECOND, buy(99)(trading) is not None))

    book = snapshot(bid("99", "5"), ask("101", "5"))
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (0, book),
            (1 * SECOND, trade(BUY, "101", "1")),
            (10 * SECOND, gap()),
            (11 * SECOND, book),
            (13 * SECOND, trade(BUY, "101", "1")),
        ],
    )
    strategy = BuysOnTimer()

    result = run_backtest(strategy, tape, [BTC])

    # The Tape says nothing between 1 s and the Gap at 10 s.
    assert strategy.returned == [
        (2, True),
        (4, True),
        (6, False),
        (8, False),
        (10, False),
        (12, True),
    ]
    assert result.summary.refused_orders == 3


def test_a_gap_in_one_symbol_leaves_the_others_tradable(tmp_path: Path) -> None:
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (10, snapshot(ask("101", "5"))),
            (10, snapshot(ask("11", "5"), symbol=ETH)),
            (20, gap()),
            (30, trade(BUY, "101", "1")),
        ],
    )

    def buy_both(trading: Trading) -> list[bool]:
        return [buy(101)(trading) is None, buy(11, symbol=ETH)(trading) is None]

    strategy = Script({2: buy_both})
    run_backtest(strategy, tape, [BTC, ETH])

    assert strategy.returned == [[True, False]]


def test_pnl_is_marked_to_the_mid_and_measured_from_the_curve(tmp_path: Path) -> None:
    def book(best_bid: str, best_ask: str) -> MarketRecord:
        return snapshot(bid(best_bid, "9"), ask(best_ask, "9"))

    tape = write_market_tape(
        tmp_path / "tape",
        [
            (0, book("99", "101")),
            (5, book("105", "107")),
            (15, book("101", "102")),
            (25, book("109", "111")),
            (35, book("111", "113")),
        ],
    )

    # Buys 2 at 101, then sells 1 at 109.
    result = run_backtest(
        Script({0: buy(101, 2), 3: sell(109)}), tape, [BTC], sample_interval_ns=10
    )

    # Mids at the samples are 106, 101.5, 110 and at the end 112.
    expected = [(0, "0"), (10, "10"), (20, "1"), (30, "17"), (35, "19")]
    assert list(
        zip(
            result.pnl_curve["timestamp"].dt.epoch("ns"),
            result.pnl_curve["pnl"],
            strict=True,
        )
    ) == [(timestamp, Decimal(pnl)) for timestamp, pnl in expected]
    summary = result.summary
    assert summary.pnl == Decimal(19)
    assert summary.max_drawdown == Decimal(9)
    assert summary.turnover == Decimal(2 * 101 + 109)
    assert summary.fill_ratio == 1
    # The changes 10, -9 and 16: mean 17/3 over sample deviation 13.0512, in 10 ns steps.
    assert summary.sharpe == pytest.approx(
        17 / 3 / 13.051181300301263 * (365 * 24 * 3600 * SECOND / 10) ** 0.5
    )


def test_fees_are_charged_on_every_fill_and_taken_off_the_pnl(tmp_path: Path) -> None:
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (10, snapshot(bid("99", "5"), ask("101", "5"))),
            (20, trade(BUY, "111", "1")),
        ],
    )

    # Buys 2 at 101 on arrival, then sells 1 at 110 while resting. The Mid stays at 100.
    def orders(trading: Trading) -> object:
        return buy(101, 2)(trading), sell(110)(trading)

    strategy = Script({0: orders})

    free = run_backtest(Script({0: orders}), tape, [BTC])
    charged = run_backtest(strategy, tape, [BTC], fee_rates=FeeRates(maker=50_000, taker=100_000))

    assert free.summary.pnl == Decimal(-2 * 101 + 110 + 100)
    assert free.summary.fees == 0
    assert charged.trades["fee"].to_list() == [Decimal("0.202"), Decimal("0.055")]
    assert [fill.fee for fill in strategy.fills] == [20_200_000, 5_500_000]
    assert charged.summary.fees == Decimal("0.257")
    assert charged.summary.pnl == free.summary.pnl - Decimal("0.257")
    assert charged.pnl_curve["pnl"].to_list()[-1] == charged.summary.pnl
    assert charged.summary.turnover == free.summary.turnover
    assert charged.summary.maker_fee_rate == Decimal("0.0005")
    assert charged.summary.taker_fee_rate == Decimal("0.001")
    assert charged.summary.output_hash != free.summary.output_hash


def test_latency_lets_an_order_meet_the_book_of_its_arrival(tmp_path: Path) -> None:
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (100, snapshot(bid("99", "5"), ask("101", "5"))),
            (109, update(ask("101", "0"), ask("102", "5"))),
            (110, update(ask("102", "0"), ask("103", "5"))),
            (120, trade(BUY, "103", "1")),
        ],
    )

    def fills(latency_ns: int) -> list[tuple[object, ...]]:
        strategy = Script({0: buy(105)})
        result = run_backtest(strategy, tape, [BTC], latency_ns=latency_ns)
        assert strategy.returned == [fill.order_id for fill in strategy.fills]
        assert result.summary.latency_ns == latency_ns
        return result.trades.select(
            pl.col("timestamp").dt.epoch("ns"), "tape_offset", "price"
        ).rows()

    assert fills(0) == [(100, 0, Decimal(101))]
    # Before the record stamped at the moment of arrival, after every earlier one.
    assert fills(9) == [(109, 0, Decimal(101))]
    assert fills(10) == [(110, 1, Decimal(102))]
    assert fills(11) == [(111, 2, Decimal(103))]


def test_an_order_misses_the_trades_before_its_arrival(tmp_path: Path) -> None:
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (100, snapshot(ask("105", "5"))),
            (110, trade(SELL, "100", "1")),
            (120, trade(SELL, "100", "1")),
        ],
    )
    strategy = Script({0: buy(100)})

    result = run_backtest(strategy, tape, [BTC], latency_ns=15)

    assert result.trades["tape_offset"].to_list() == [2]
    assert strategy.calls == [
        ("TopOfBookChanged", 100),
        ("Trade", 110),
        ("fill", 120),
        ("Trade", 120),
    ]


def test_an_order_arrives_between_the_records_the_strategy_does_not_see(tmp_path: Path) -> None:
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (100, snapshot(bid("99", "5"), ask("101", "5"))),
            (105, update(ask("101", "5"), ask("102", "5"))),
            (115, update(bid("90", "5"))),
            (200, trade(BUY, "101", "1")),
        ],
    )
    strategy = Script({0: buy(101)})

    run_backtest(strategy, tape, [BTC], latency_ns=10)

    assert strategy.calls == [("TopOfBookChanged", 100), ("fill", 110), ("Trade", 200)]


def test_delayed_orders_arrive_in_the_order_they_were_sent(tmp_path: Path) -> None:
    class SendsOnEveryCallback(Script):
        timer_interval_ns = 10

        def on_timer(self, trading: Trading) -> None:
            super().on_timer(trading)
            self.returned.append(buy(102)(trading))

        def on_fill(self, fill: OrderFilled, trading: Trading) -> None:
            super().on_fill(fill, trading)
            if len(self.fills) == 1:
                self.returned.append(buy(101)(trading))

    tape = write_market_tape(
        tmp_path / "tape",
        [(100, snapshot(ask("101", "3"), ask("102", "5"))), (125, trade(BUY, "102", "1"))],
    )
    strategy = SendsOnEveryCallback({0: buy(101)})

    result = run_backtest(strategy, tape, [BTC], latency_ns=10)

    # The fill at 110 comes before the timer at 110. What the timer sends at 120 arrives too late.
    assert strategy.calls == [
        ("TopOfBookChanged", 100),
        ("fill", 110),
        ("timer", 110),
        ("fill", 120),
        ("fill", 120),
        ("timer", 120),
        ("Trade", 125),
    ]
    assert strategy.returned == [1, 2, 3, 4]
    assert [fill.order_id for fill in strategy.fills] == [1, 2, 3]
    assert result.trades["order_id"].to_list() == [1, 2, 3]
    assert (result.summary.orders, result.summary.refused_orders) == (3, 0)
    assert result.summary.fill_ratio == 1


def test_a_delayed_order_keeps_its_id_over_partial_fills(tmp_path: Path) -> None:
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (100, snapshot(ask("105", "5"))),
            (120, trade(SELL, "100", "1")),
            (130, trade(SELL, "100", "1")),
        ],
    )
    strategy = Script({0: buy(100, 2)})

    run_backtest(strategy, tape, [BTC], latency_ns=10)

    assert [(fill.order_id, fill.remaining) for fill in strategy.fills] == [(1, ONE), (1, 0)]


@pytest.mark.parametrize("latency_ns", [10, 6 * SECOND])
def test_an_order_that_finds_no_current_book_on_arrival_is_refused(
    tmp_path: Path, latency_ns: int
) -> None:
    # The book is lost to the Gap at first, and by the later arrival to an outage.
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (100, snapshot(bid("99", "5"), ask("101", "5"))),
            *([(105, gap())] if latency_ns == 10 else []),
            (10 * SECOND, trade(BUY, "110", "1")),
        ],
    )
    strategy = Script({0: buy(101)})

    result = run_backtest(strategy, tape, [BTC], latency_ns=latency_ns)

    assert strategy.returned == [1]
    assert strategy.refused == [1]
    assert strategy.fills == []
    assert (result.summary.orders, result.summary.refused_orders) == (0, 1)


def test_the_reference_strategy_quotes_again_after_a_refusal_on_arrival(tmp_path: Path) -> None:
    book = snapshot(bid("99", "5"), ask("101", "5"))
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (0, book),
            (15, gap()),
            (25, book),
            (45, trade(SELL, "98", "1")),
        ],
    )
    strategy = JoinBestPrices(order_quantity=ONE, max_exposure=ONE, timer_interval_ns=10)

    summary = run_backtest(strategy, tape, [BTC], latency_ns=9).summary

    assert (summary.refused_orders, summary.orders, summary.fills) == (4, 2, 1)


def test_the_output_hash_repeats_with_fees_and_latency(tmp_path: Path) -> None:
    session = random_session(seed=18, count=600)
    tape = write_market_tape(tmp_path / "tape", session)
    split = write_market_tape(tmp_path / "split", session, segment_bytes=2000)

    def run(source: Path, *, taker: int = 100_000, latency_ns: int = 3 * SECOND) -> BacktestResult:
        return run_backtest(
            JoinBestPrices(order_quantity=ONE, max_exposure=5 * ONE),
            source,
            [BTC, ETH],
            fee_rates=FeeRates(maker=50_000, taker=taker),
            latency_ns=latency_ns,
        )

    first, second, from_split = run(tape), run(tape), run(split)

    assert first.summary.fills > 20
    assert first.trades["fee"].sum() == first.summary.fees > 0
    assert first.summary == second.summary == from_split.summary
    assert first.trades.equals(second.trades)
    assert first.pnl_curve.equals(from_split.pnl_curve)
    assert run(tape, latency_ns=4 * SECOND).summary.output_hash != first.summary.output_hash


def test_a_backtest_that_never_trades_has_no_ratios(tmp_path: Path) -> None:
    tape = write_market_tape(tmp_path / "tape", [(i, snapshot(bid("99", "5"))) for i in range(50)])

    summary = run_backtest(Script(), tape, [BTC], sample_interval_ns=10).summary

    assert summary.sharpe is None
    assert summary.fill_ratio is None
    assert summary.pnl == summary.max_drawdown == summary.turnover == Decimal(0)
    assert summary.tape_records == 50


def test_the_same_backtest_twice_gives_the_same_hashes_and_files(tmp_path: Path) -> None:
    session = random_session(seed=17, count=600)
    tape = write_market_tape(tmp_path / "tape", session)
    split = write_market_tape(tmp_path / "split", session, segment_bytes=2000)

    def run(source: Path, **params: int) -> BacktestResult:
        strategy = JoinBestPrices(order_quantity=ONE, max_exposure=5 * ONE, **params)
        return run_backtest(strategy, source, [ETH, BTC])

    first, second, from_split = run(tape), run(tape), run(split)
    slower = run(tape, timer_interval_ns=20 * SECOND)

    assert first.summary.fills > 20
    assert first.summary == second.summary == from_split.summary
    assert slower.summary.tape_hash == first.summary.tape_hash
    assert slower.summary.output_hash != first.summary.output_hash
    first.write(tmp_path / "first")
    second.write(tmp_path / "second")
    files = sorted(path.name for path in (tmp_path / "first").iterdir())
    assert files == ["pnl_curve.parquet", "summary.parquet", "trades.parquet"]
    for name in files:
        assert (tmp_path / "first" / name).read_bytes() == (tmp_path / "second" / name).read_bytes()


def test_the_tape_hash_changes_with_the_range_and_the_symbols(tmp_path: Path) -> None:
    tape = write_market_tape(tmp_path / "tape", random_session(seed=1, count=100))

    hashes = {
        run_backtest(Script(), tape, symbols, until=until).summary.tape_hash
        for symbols in ([BTC], [ETH], [BTC, ETH])
        for until in (50, None)
    }

    assert len(hashes) == 6


def test_a_range_starts_with_the_book_of_the_records_before_it(tmp_path: Path) -> None:
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (1 * SECOND, snapshot(bid("99", "5"), ask("101", "5"))),
            (2 * SECOND, update(ask("100", "5"))),
            (3 * SECOND, trade(BUY, "100", "1")),
            (4 * SECOND, trade(BUY, "100", "1")),
        ],
    )
    epoch = datetime(1970, 1, 1, tzinfo=UTC)

    for start, until in ((2, 3), (epoch + timedelta(seconds=3), epoch + timedelta(seconds=4))):
        strategy = Script({0: buy(100)})
        result = run_backtest(strategy, tape, [BTC], start=start, until=until)

        assert strategy.calls == [("Trade", 3 * SECOND), ("fill", 3 * SECOND)]
        assert result.trades["price"].to_list() == [Decimal(100)]
        assert result.summary.tape_records == 1


def test_results_are_read_back_from_parquet(tmp_path: Path) -> None:
    tape = write_market_tape(tmp_path / "tape", random_session(seed=2, count=300))
    strategy = JoinBestPrices(order_quantity=ONE, max_exposure=3 * ONE)
    result = run_backtest(
        strategy, tape, [BTC], fee_rates=FeeRates(maker=50_000, taker=100_000), latency_ns=10
    )

    result.write(tmp_path / "out")

    assert pl.read_parquet(tmp_path / "out" / "pnl_curve.parquet").equals(result.pnl_curve)
    assert pl.read_parquet(tmp_path / "out" / "trades.parquet").equals(result.trades)
    (row,) = pl.read_parquet(tmp_path / "out" / "summary.parquet").rows(named=True)
    assert row["strategy"] == "JoinBestPrices"
    assert row["params"] == (
        '{"max_exposure": 300000000, "order_quantity": 100000000, "timer_interval_ns": 10000000000}'
    )
    assert row["symbols"] == [BTC]
    assert row["queue_model"] == "proportional"
    assert (row["maker_fee_rate"], row["latency_ns"]) == (Decimal("0.0005"), 10)
    assert row["tape_hash"] == result.summary.tape_hash
    assert row["output_hash"] == result.summary.output_hash
    for name in ("pnl", "max_drawdown", "sharpe", "turnover", "fees", "fill_ratio", "fills"):
        assert row[name] == getattr(result.summary, name)
        assert row[name] is not None
    with pytest.raises(FileExistsError):
        result.write(tmp_path / "out")


def test_a_range_without_market_records_is_refused(tmp_path: Path) -> None:
    tape = write_market_tape(tmp_path / "tape", [(1, snapshot(bid("99", "5")))])

    with pytest.raises(EmptyTapeRangeError):
        run_backtest(Script(), tape, [ETH])
    with pytest.raises(EmptyTapeRangeError):
        run_backtest(Script(), tape, [BTC], start=1)


def test_params_the_results_cannot_hold_are_refused(tmp_path: Path) -> None:
    @dataclass
    class TakesASet(Strategy):
        names: frozenset[str] = frozenset({"a"})

    tape = write_market_tape(tmp_path / "tape", [(1, snapshot(bid("99", "5")))])

    with pytest.raises(TypeError, match="not JSON serializable"):
        run_backtest(TakesASet(), tape, [BTC])


def test_mistakes_in_the_arguments_are_refused(tmp_path: Path) -> None:
    tape = write_market_tape(tmp_path / "tape", [(1, snapshot(bid("99", "5")))])
    slow_timer = Script()
    slow_timer.timer_interval_ns = 0

    with pytest.raises(ValueError, match="time zone"):
        run_backtest(Script(), tape, [BTC], start=datetime(2026, 12, 1))
    with pytest.raises(ValueError, match="at least one symbol"):
        run_backtest(Script(), tape, [])
    with pytest.raises(ValueError, match="sample_interval_ns"):
        run_backtest(Script(), tape, [BTC], sample_interval_ns=0)
    with pytest.raises(ValueError, match="timer_interval_ns"):
        run_backtest(slow_timer, tape, [BTC])
    with pytest.raises(ValueError, match="latency_ns"):
        run_backtest(Script(), tape, [BTC], latency_ns=-1)
    with pytest.raises(ValueError, match="fee rate"):
        run_backtest(Script(), tape, [BTC], fee_rates=FeeRates(maker=-1))
    with pytest.raises(ValueError, match="ETHUSDT is not replayed"):
        run_backtest(Script({0: buy(1, symbol=ETH)}), tape, [BTC])
    with pytest.raises(ValueError, match="must be positive"):
        run_backtest(Script({0: buy(0)}), tape, [BTC])


def test_the_reference_strategy_keeps_its_exposure_within_its_limit(tmp_path: Path) -> None:
    @dataclass
    class Watched(JoinBestPrices):
        exposures: list[int] = field(default_factory=list, init=False)

        def on_timer(self, trading: Trading) -> None:
            super().on_timer(trading)
            for side, sign in ((Side.BUY, 1), (Side.SELL, -1)):
                self.exposures.append(sign * self._position[BTC] + self._open[BTC, side])

    tape = write_market_tape(tmp_path / "tape", random_session(seed=3, count=600))
    strategy = Watched(order_quantity=2 * ONE, max_exposure=5 * ONE)

    result = run_backtest(strategy, tape, [BTC])

    assert result.summary.fills > 10
    assert 4 * ONE <= max(strategy.exposures) <= 5 * ONE
