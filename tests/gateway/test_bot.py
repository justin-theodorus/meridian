"""A Bot trading through a real gateway, over sockets, on a scripted Venue and market."""

import asyncio
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from queue import Empty
from uuid import UUID

import pytest
from market_tape import BTC, ask, bid, gap, snapshot, write_market_tape
from market_tape import trade as tape_trade
from tick_bus import send, tick

from meridian.backtest import Strategy, Subscription, Trading, run_backtest
from meridian.bot import GatewayRefusedError, SubmitUnansweredError, runner
from meridian.bot import gateway as bot_gateway
from meridian.bus import Tick, TickTrade
from meridian.engine import OrderFilled, Side, SubmitOrder, TimeInForce, TopOfBookChanged
from meridian.gateway import GatewaySettings, _ticks
from meridian.gateway._submit_gate import RETRY_AFTER_SECONDS, SubmitGate
from meridian.gateway.venue import VenueRejectedError
from meridian.marketdata import Side as MarketSide

from .binance_trading import wait_until
from .fake_venue import FakeVenue
from .live_bot import (
    TIMEOUT_SECONDS,
    Cut,
    Network,
    Probe,
    idempotency_keys,
    listening,
    new_api_key,
    running_bot,
)
from .trader import Trader

ONE = 10**8
MS = 10**6


@pytest.fixture(autouse=True)
def _retry_quickly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_ticks, "RETRY_SECONDS", 0.05)
    monkeypatch.setattr(bot_gateway, "_INITIAL_BACKOFF_SECONDS", 0.01)
    monkeypatch.setattr(bot_gateway, "_MAX_BACKOFF_SECONDS", 0.05)


@pytest.fixture
def submit_limit() -> int:
    return 100


@pytest.fixture
def gateway_settings(
    gateway_settings: GatewaySettings, tick_bus: str, submit_limit: int
) -> GatewaySettings:
    return replace(gateway_settings, kafka_bootstrap_servers=tick_bus, submit_limit=submit_limit)


@pytest.fixture
def network(trader: Trader) -> Iterator[Network]:
    with listening(trader.client) as url:
        network = Network(url)
        with network.running():
            yield network


class Market:
    """Moves the top of the book, so that every tick reaches a strategy."""

    def __init__(self, bus: str) -> None:
        self._bus = bus
        self._bid = 100

    @property
    def bid(self) -> int:
        """The newest move's, in the units a strategy sees."""
        return self._bid * ONE

    def move(self, *, age: timedelta = timedelta(0)) -> None:
        self._bid += 1
        moved = tick(BTC, str(self._bid), "60001", published_at=datetime.now(UTC) - age)
        send(self._bus, moved)

    def lose_the_book(self) -> None:
        # A trade, so that a strategy hears of it.
        lost = tick(BTC, "1", "2", public_trade("1"), published_at=datetime.now(UTC))
        send(self._bus, lost.model_copy(update={"bid": None, "ask": None, "mid": None}))


@pytest.fixture
def market(tick_bus: str) -> Market:
    return Market(tick_bus)


type Bot = tuple[Probe, Future[None]]


@pytest.fixture
def bot(trader: Trader, network: Network, market: Market) -> Iterator[Bot]:
    """A Bot that already gets ticks."""
    probe = Probe()
    with running_bot(probe, network.url, trader.account_id, new_api_key(trader)) as running:
        follow(probe, market)
        yield probe, running


def follow(probe: Probe, market: Market) -> None:
    """Return once the Bot has every move, so that none is left to run a later action."""
    deadline = time.monotonic() + TIMEOUT_SECONDS
    while probe.ticks.empty():
        assert time.monotonic() < deadline, "the Bot got no tick"
        market.move()
        time.sleep(0.05)
    wait_until(lambda: newest_bid(probe) == market.bid, "the Bot to have the newest move")


def newest_bid(probe: Probe) -> int | None:
    match probe.ticks.queue[-1]:
        case TopOfBookChanged(bid=bid) if bid is not None:
            return bid.price
        case _:
            return None


def public_trade(price: str, quantity: str = "1", side: str = "SELL") -> TickTrade:
    return TickTrade.model_validate(
        {
            "side": side,
            "price": price,
            "quantity": quantity,
            "traded_at": "2026-01-02T03:04:05Z",
        }
    )


def buy(price: int = 60_000, quantity: int = ONE) -> Callable[[Trading], int | None]:
    return lambda trading: trading.submit(
        symbol=BTC, side=Side.BUY, price=price * ONE, quantity=quantity
    )


def do(probe: Probe, market: Market, action: Callable[[Trading], object]) -> object:
    """What the action returns in a callback of the strategy."""
    done = probe.at_next_tick(action)
    market.move()
    return done.result(TIMEOUT_SECONDS)


# The same strategy, the same events


class Log(Strategy):
    """Buys 3 at 101 at its first tick."""

    def __init__(self) -> None:
        self.events: list[object] = []

    def on_tick(self, tick: object, trading: Trading) -> None:
        is_first = not self.events
        self.events.append(tick)
        if is_first:
            trading.submit(symbol=BTC, side=Side.BUY, price=101 * ONE, quantity=3 * ONE)

    def on_fill(self, fill: OrderFilled, trading: Trading) -> None:
        self.events.append(fill)


def described(event: object) -> object:
    """An event as text, without the IDs of a fill, which each runner numbers itself."""
    if not isinstance(event, OrderFilled):
        return repr(event)
    assert type(event.fill_id.tape_offset) is type(event.order_id) is int
    return type(event), event.symbol, event.side, event.price, event.quantity, event.remaining


def test_a_strategy_gets_the_events_of_a_backtest(
    tmp_path: Path, tick_bus: str, trader: Trader, network: Network, fake_venue: FakeVenue
) -> None:
    # The first two of the order fill at once, and the last trade goes through its price.
    tape = write_market_tape(
        tmp_path / "tape",
        [
            (10, snapshot(bid("100", "1"), ask("101", "2"))),
            (20, tape_trade(MarketSide.BUY, "102.5", "0.25")),
            (30, gap()),
            (40, snapshot(bid("99.5", "1"), ask("101", "2"))),
            (50, tape_trade(MarketSide.SELL, "99", "0.5")),
        ],
    )
    in_backtest, live = Log(), Log()
    run_backtest(in_backtest, tape, [BTC])

    def live_tick(bid_price: str, *trades: TickTrade) -> Tick:
        return tick(BTC, bid_price, "101", *trades, published_at=datetime.now(UTC))

    with running_bot(live, network.url, trader.account_id, new_api_key(trader)):

        def has_ordered() -> bool:
            send(tick_bus, live_tick("100"))
            return bool(fake_venue.placed)

        wait_until(has_ordered, "the strategy's order")
        ref = fake_venue.placed[0].ref
        fake_venue.fill(ref, "2", price="101")
        wait_until(lambda: len(live.events) == 2, "the first fill")
        without_book = live_tick("1", public_trade("102.5", "0.25", "BUY")).model_copy(
            update={"bid": None, "ask": None, "mid": None}
        )
        send(tick_bus, without_book, live_tick("99.5"))
        wait_until(lambda: len(live.events) == 4, "the new book")
        fake_venue.fill(ref, "1", price="101")
        wait_until(lambda: len(live.events) == 5, "the second fill")
        send(tick_bus, live_tick("99.5", public_trade("99", "0.5")))
        wait_until(lambda: len(live.events) == 6, "the last trade")

    assert [described(event) for event in live.events] == [
        described(event) for event in in_backtest.events
    ]


def test_a_strategy_gets_only_the_ticks_it_subscribed_to(
    tick_bus: str, trader: Trader, network: Network, market: Market
) -> None:
    probe = Probe(subscription=Subscription(trades=False))
    with running_bot(probe, network.url, trader.account_id, new_api_key(trader)):
        follow(probe, market)
        market.lose_the_book()
        market.move()
        wait_until(lambda: probe.ticks.qsize() >= 2, "the next top of the book")

    assert {type(each).__name__ for each in probe.ticks.queue} == {"TopOfBookChanged"}


def test_only_fills_of_the_strategys_own_orders_are_delivered(
    bot: Bot, market: Market, trader: Trader, fake_venue: FakeVenue
) -> None:
    probe, _ = bot
    someone_elses = trader.place()
    order_id = do(probe, market, buy())
    [_, own] = fake_venue.placed

    fake_venue.fill(someone_elses, "1")
    fake_venue.fill(own.ref, "0.25", price="59999.5")
    fake_venue.fill(own.ref, "0.75", price="60000", fee_asset="BTC")

    first, second = (probe.fills.get(timeout=TIMEOUT_SECONDS) for _ in range(2))
    assert first.order_id == second.order_id == order_id
    assert (first.price, first.quantity, first.remaining) == (
        5_999_950_000_000,
        25_000_000,
        75_000_000,
    )
    assert (second.quantity, second.remaining) == (75_000_000, 0)
    assert first.fill_id != second.fill_id
    # Only a fee in the Quote asset is passed on.
    assert (first.fee, second.fee) == (1_000_000, 0)
    assert probe.fills.empty()


# Refusals


def refuse_by_risk_limit(trader: Trader, _: FakeVenue) -> None:
    trader.set_limits(max_order_notional="1")


def refuse_by_kill_switch(trader: Trader, _: FakeVenue) -> None:
    assert trader.client.post(trader.kill_switch_url, json={"action": "engage"}).is_success


def refuse_at_the_venue(_: Trader, fake_venue: FakeVenue) -> None:
    fake_venue.next_submit_error = VenueRejectedError("no current book")


@pytest.mark.parametrize(
    "refuse", [refuse_by_risk_limit, refuse_by_kill_switch, refuse_at_the_venue]
)
def test_a_refused_order_has_no_id(
    refuse: Callable[[Trader, FakeVenue], None],
    bot: Bot,
    market: Market,
    trader: Trader,
    fake_venue: FakeVenue,
) -> None:
    probe, running = bot
    refuse(trader, fake_venue)

    assert do(probe, market, buy()) is None

    assert fake_venue.placed == []
    assert not running.done()


@pytest.mark.parametrize("submit_limit", [1])
def test_an_order_above_the_submit_limit_has_no_id(
    bot: Bot, market: Market, trader: Trader
) -> None:
    probe, _ = bot
    trader.place()

    assert do(probe, market, buy()) is None


def test_orders_are_refused_while_there_is_no_current_book(
    bot: Bot, market: Market, network: Network
) -> None:
    probe, _ = bot
    refused = probe.at_next_tick(buy())
    market.lose_the_book()
    assert refused.result(TIMEOUT_SECONDS) is None
    assert network.submits == []

    assert do(probe, market, buy()) is not None


def test_orders_are_refused_while_the_last_tick_is_old(
    bot: Bot, market: Market, network: Network
) -> None:
    probe, _ = bot
    refused = probe.at_next_tick(buy())
    market.move(age=timedelta(seconds=6))
    assert refused.result(TIMEOUT_SECONDS) is None
    assert network.submits == []

    assert do(probe, market, buy()) is not None


def test_a_book_ages_while_no_tick_comes(
    bot: Bot, market: Market, network: Network, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe, _ = bot
    monkeypatch.setattr(runner, "MAX_BOOK_AGE_NS", 200 * MS)

    def buy_later(trading: Trading) -> int | None:
        time.sleep(0.3)
        return buy()(trading)

    assert do(probe, market, buy_later) is None
    assert network.submits == []


def test_trades_alone_do_not_keep_a_book_current(
    bot: Bot, market: Market, tick_bus: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe, _ = bot
    monkeypatch.setattr(runner, "MAX_BOOK_AGE_NS", 1000 * MS)
    frozen = tick(BTC, "90", "60001", published_at=datetime.now(UTC))
    send(tick_bus, frozen)
    time.sleep(1.2)

    refused = probe.at_next_tick(buy())
    trades = (public_trade("60000"),)
    now = datetime.now(UTC)
    send(tick_bus, frozen.model_copy(update={"published_at": now, "trades": trades}))
    assert refused.result(TIMEOUT_SECONDS) is None

    assert do(probe, market, buy()) is not None


def test_an_order_that_is_canceled_and_then_rejected_has_no_id(
    bot: Bot, market: Market, trader: Trader, fake_venue: FakeVenue
) -> None:
    probe, _ = bot
    fake_venue.next_submit_error = VenueRejectedError("no current book")
    fake_venue.hold_acknowledgements()
    submitted = probe.at_next_tick(buy())
    market.move()
    assert fake_venue.submit_arrived.wait(TIMEOUT_SECONDS)
    refuse_by_kill_switch(trader, fake_venue)
    [order] = trader.list()
    assert order["status"] == "PENDING_CANCEL"
    fake_venue.release_acknowledgements()

    assert submitted.result(TIMEOUT_SECONDS) is None


def test_an_invalid_order_ends_the_bot_as_it_ends_a_backtest(bot: Bot, market: Market) -> None:
    probe, running = bot
    with pytest.raises(ValueError, match="must be positive"):
        do(probe, market, buy(quantity=0))
    with pytest.raises(ValueError, match="must be positive"):
        running.result(TIMEOUT_SECONDS)


# Failures of the network


@pytest.mark.parametrize("cut", Cut)
def test_a_retried_submit_places_one_order(
    cut: Cut, bot: Bot, market: Market, trader: Trader, network: Network, fake_venue: FakeVenue
) -> None:
    probe, _ = bot
    network.submit_cuts = [cut, cut]

    order_id = do(probe, market, buy())

    assert len(network.submits) == 3
    assert len(set(idempotency_keys(network.submits))) == 1
    [placed] = fake_venue.placed
    assert len(trader.list()) == 1
    fake_venue.fill(placed.ref, "1")
    assert probe.fills.get(timeout=TIMEOUT_SECONDS).order_id == order_id


def test_each_order_has_its_own_idempotency_key(bot: Bot, market: Market, network: Network) -> None:
    probe, _ = bot
    assert do(probe, market, buy()) != do(probe, market, buy())
    assert len(set(idempotency_keys(network.submits))) == 2


def test_a_submit_refused_for_overload_is_repeated_once_the_gateway_wants_it(
    bot: Bot, market: Market, network: Network, trader: Trader, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe, _ = bot
    has_turn = SubmitGate._has_turn
    refused_at: list[float] = []

    async def refuse_first(gate: SubmitGate) -> bool:
        if not refused_at:
            refused_at.append(time.monotonic())
            return False
        assert time.monotonic() - refused_at[0] >= RETRY_AFTER_SECONDS
        return await has_turn(gate)

    monkeypatch.setattr(SubmitGate, "_has_turn", refuse_first)

    assert do(probe, market, buy()) is not None
    assert len(network.submits) == 2
    assert len(set(idempotency_keys(network.submits))) == 1
    assert len(trader.list()) == 1


def test_a_submit_that_is_never_answered_ends_the_bot(
    bot: Bot, market: Market, network: Network, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe, running = bot
    monkeypatch.setattr(bot_gateway, "SUBMIT_DEADLINE_SECONDS", 0.2)
    network.submit_cuts = [Cut.BEFORE_THE_GATEWAY] * 100

    with pytest.raises(SubmitUnansweredError):
        do(probe, market, buy())
    with pytest.raises(SubmitUnansweredError):
        running.result(TIMEOUT_SECONDS)


def test_fills_during_an_outage_are_delivered_once(
    bot: Bot, market: Market, network: Network, fake_venue: FakeVenue
) -> None:
    probe, _ = bot
    do(probe, market, buy())
    [placed] = fake_venue.placed
    for _ in range(4):
        network.cut_all()
        fake_venue.fill(placed.ref, "0.25")

    remaining = [probe.fills.get(timeout=TIMEOUT_SECONDS).remaining for _ in range(4)]
    assert remaining == [75_000_000, 50_000_000, 25_000_000, 0]
    follow_again = probe.ticks.qsize()
    wait_until(
        lambda: market.move() or probe.ticks.qsize() > follow_again,  # type: ignore[func-returns-value]
        "ticks after the outage",
    )
    assert probe.fills.empty()


def test_a_wrong_api_key_ends_the_bot(trader: Trader, network: Network) -> None:
    with (
        running_bot(Probe(), network.url, trader.account_id, "wrong") as running,
        pytest.raises(GatewayRefusedError, match="401"),
    ):
        running.result(TIMEOUT_SECONDS)


def test_the_api_key_of_another_account_ends_the_bot(
    trader: Trader, new_trader: Callable[[str], Trader], network: Network
) -> None:
    other = new_trader("bob")
    with (
        running_bot(Probe(), network.url, other.account_id, new_api_key(trader)) as running,
        pytest.raises(GatewayRefusedError),
    ):
        running.result(TIMEOUT_SECONDS)


def test_a_bot_can_be_stopped_during_a_submit(
    trader: Trader, network: Network, market: Market, fake_venue: FakeVenue
) -> None:
    probe = Probe()
    fake_venue.hold_acknowledgements()
    with running_bot(probe, network.url, trader.account_id, new_api_key(trader)):
        follow(probe, market)
        submitted = probe.at_next_tick(buy())
        market.move()
        assert fake_venue.submit_arrived.wait(TIMEOUT_SECONDS)
    fake_venue.release_acknowledgements()

    assert submitted.exception(0) is not None


def test_an_order_without_an_answer_from_the_venue_counts_as_open(
    bot: Bot, market: Market, fake_venue: FakeVenue, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe, _ = bot
    monkeypatch.setattr(runner, "OUTCOME_TIMEOUT_SECONDS", 0.1)
    fake_venue.hold_acknowledgements()

    order_id = do(probe, market, buy())

    fake_venue.release_acknowledgements()
    fake_venue.fill(fake_venue.placed[0].ref, "1")
    assert probe.fills.get(timeout=TIMEOUT_SECONDS).order_id == order_id


# Timers


def test_the_timer_runs_without_ticks_and_catches_up_with_one_call(
    trader: Trader, network: Network, market: Market
) -> None:
    probe = Probe(timer_interval_ns=100 * MS)
    with running_bot(probe, network.url, trader.account_id, new_api_key(trader)):
        with pytest.raises(Empty):
            probe.timers.get(timeout=0.3)  # It counts from the first tick.
        follow(probe, market)
        quiet = [probe.timers.get(timeout=TIMEOUT_SECONDS) for _ in range(3)]
        do(probe, market, lambda _: time.sleep(0.55))
        while probe.timers.get(timeout=TIMEOUT_SECONDS) < time.time_ns() - 60 * MS:
            pass

    called = [*quiet, *probe.timers.queue]
    assert all((each - called[0]) % (100 * MS) == 0 for each in called)
    gaps = [later - earlier for earlier, later in pairwise(quiet)]
    assert all(each >= 100 * MS for each in gaps)


@pytest.mark.parametrize(
    ("price", "time_in_force", "placed_as"),
    [
        (100 * ONE, TimeInForce.GTC, ("LIMIT", "GTC")),
        (100 * ONE, TimeInForce.IOC, ("LIMIT", "IOC")),
        (None, TimeInForce.IOC, ("MARKET", "IOC")),
    ],
)
def test_the_gateway_client_places_the_kind_of_order_it_is_given(
    trader: Trader,
    network: Network,
    price: int | None,
    time_in_force: TimeInForce,
    placed_as: tuple[str, str],
) -> None:
    order = SubmitOrder(
        symbol=BTC, side=Side.BUY, price=price, quantity=ONE, time_in_force=time_in_force
    )
    api_key = new_api_key(trader)

    async def submit() -> UUID | None:
        async with bot_gateway.GatewayClient(
            network.url, UUID(trader.account_id), api_key
        ) as client:
            return await client.submit(order, "key")

    order_id = asyncio.run(submit())

    [placed] = trader.list()
    assert placed["id"] == str(order_id)
    assert (placed["type"], placed["time_in_force"]) == placed_as
