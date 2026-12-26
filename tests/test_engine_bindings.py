"""The engine called from Python, checked against a trace the C++ tests wrote."""

import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from meridian.engine import (
    BookSnapshot,
    BookUpdate,
    CancelOrder,
    CancelRejected,
    Command,
    Engine,
    Event,
    FeeRates,
    FillId,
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

# Written by cpp/tests/engine_trace_test.cpp, which documents the format and how to update it.
TRACE = Path(__file__).parent / "engine_trace.txt"


def _submit(offset: int, side: Side, price: int, quantity: int, symbol: str = "BTCUSDT") -> Command:
    return Command(offset, SubmitOrder(symbol=symbol, side=side, price=price, quantity=quantity))


def _parse_submit(
    offset: str, symbol: str, side: str, price: str, quantity: str, time_in_force: str
) -> Command:
    order = SubmitOrder(
        symbol=symbol,
        side=Side[side],
        price=None if price == "none" else int(price),
        quantity=int(quantity),
        time_in_force=TimeInForce[time_in_force],
    )
    return Command(int(offset), order)


def _parse_levels(levels: tuple[str, ...]) -> list[PriceLevel]:
    fields = [level.split(":") for level in levels]
    return [
        PriceLevel(side=Side[side], price=int(price), size=int(size))
        for side, price, size in fields
    ]


def _parse_snapshot(offset: str, symbol: str, *levels: str) -> Command:
    return Command(int(offset), BookSnapshot(symbol=symbol, levels=_parse_levels(levels)))


def _parse_update(offset: str, symbol: str, *levels: str) -> Command:
    return Command(int(offset), BookUpdate(symbol=symbol, levels=_parse_levels(levels)))


def _parse_trade(offset: str, symbol: str, aggressor: str, price: str, size: str) -> Command:
    trade = Trade(symbol=symbol, aggressor=Side[aggressor], price=int(price), size=int(size))
    return Command(int(offset), trade)


def _parse_cancel(offset: str, symbol: str, order_id: str) -> Command:
    return Command(int(offset), CancelOrder(symbol=symbol, order_id=int(order_id)))


COMMAND_PARSERS: dict[str, Callable[..., Command]] = {
    "submit": _parse_submit,
    "snapshot": _parse_snapshot,
    "update": _parse_update,
    "trade": _parse_trade,
    "cancel": _parse_cancel,
}


def _format_best(level: PriceLevel | None) -> str:
    return "none" if level is None else f"{level.price}:{level.size}"


def _format_event(event: Event) -> str:
    match event:
        case OrderAccepted():
            price = "none" if event.price is None else event.price
            return (
                f"accepted {event.order_id} {event.symbol} {event.side.name} {price} "
                f"{event.quantity} {event.time_in_force.name} {event.queue_model.name}"
            )
        case OrderFilled():
            return (
                f"filled {event.fill_id.tape_offset} {event.fill_id.index} {event.order_id} "
                f"{event.symbol} {event.side.name} {event.price} {event.quantity} "
                f"{event.remaining} {event.fee}"
            )
        case TopOfBookChanged():
            return f"top {event.symbol} {_format_best(event.bid)} {_format_best(event.ask)}"
        case OrderCanceled():
            return f"canceled {event.order_id} {event.symbol} {event.remaining}"
        case CancelRejected():
            return f"cancel_rejected {event.order_id} {event.symbol} {event.reason.name}"
        case OrderExpired():
            return f"expired {event.order_id} {event.symbol} {event.remaining}"
        case OrderRejected():
            return f"rejected {event.order_id} {event.symbol} {event.reason.name}"


def test_python_gets_the_events_and_output_hash_cpp_gets_for_the_same_commands() -> None:
    expected = TRACE.read_text().splitlines()
    engine = Engine(fee_rates=FeeRates(maker=0, taker=100_000))

    actual = []
    for line in expected:
        kind, *fields = line.split()
        if kind in COMMAND_PARSERS:
            actual.append(line)
            actual.extend(map(_format_event, engine.process(COMMAND_PARSERS[kind](*fields))))
    actual.append(f"hash {engine.output_hash:016x}")

    assert actual == expected


def test_the_queue_model_is_chosen_per_engine() -> None:
    def run(engine: Engine) -> tuple[QueueModel, list[int]]:
        """What a trade of 6 fills after half of the 10 ahead of the order were canceled."""

        def level(size: int) -> list[PriceLevel]:
            return [PriceLevel(side=Side.BUY, price=100, size=size)]

        engine.process(Command(1, BookSnapshot(symbol="BTCUSDT", levels=level(10))))
        (accepted,) = engine.process(_submit(2, Side.BUY, 100, 5))
        assert isinstance(accepted, OrderAccepted)
        engine.process(Command(3, BookUpdate(symbol="BTCUSDT", levels=level(5))))
        trade = Trade(symbol="BTCUSDT", aggressor=Side.SELL, price=100, size=6)
        events = engine.process(Command(4, trade))
        fills = [event.quantity for event in events if isinstance(event, OrderFilled)]
        return accepted.queue_model, fills

    assert run(Engine()) == (QueueModel.PROPORTIONAL, [1])
    assert run(Engine(QueueModel.PESSIMISTIC)) == (QueueModel.PESSIMISTIC, [])


def test_the_fee_rates_are_chosen_per_engine() -> None:
    one = 10**8
    engine = Engine(fee_rates=FeeRates(maker=50_000, taker=100_000))
    engine.process(_submit(1, Side.SELL, 100 * one, one))

    _, taker, maker = engine.process(_submit(2, Side.BUY, 100 * one, one))

    assert isinstance(taker, OrderFilled)
    assert isinstance(maker, OrderFilled)
    assert (taker.fee, maker.fee) == (10_000_000, 5_000_000)
    with pytest.raises(ValueError, match="fee rate"):
        Engine(fee_rates=FeeRates(taker=one + 1))


def test_a_batch_stays_readable_after_later_commands_and_the_engine_are_gone() -> None:
    engine = Engine()
    engine.process(_submit(1, Side.SELL, 100, 5))
    batch = engine.process(_submit(2, Side.BUY, 100, 5))
    engine.process(_submit(3, Side.BUY, 90, 1))
    del engine

    accepted, buy_fill, sell_fill = batch
    del batch

    assert isinstance(accepted, OrderAccepted)
    assert accepted.order_id == 2
    assert isinstance(buy_fill, OrderFilled)
    assert buy_fill.fill_id == FillId(2, 0)
    assert isinstance(sell_fill, OrderFilled)
    assert sell_fill.fill_id == FillId(2, 1)
    assert sell_fill.order_id == 1


def test_a_batch_is_indexed_like_a_sequence() -> None:
    engine = Engine()
    engine.process(_submit(1, Side.SELL, 100, 5))
    batch = engine.process(_submit(2, Side.BUY, 100, 5))

    assert len(batch) == 3
    assert [batch[0], batch[1], batch[2]] == list(batch)
    assert batch[-1] == batch[2]
    for index in (3, -4):
        with pytest.raises(IndexError):
            batch[index]


def test_unread_events_leave_no_python_objects() -> None:
    resting_orders = 1_000
    engine = Engine()
    for offset in range(resting_orders):
        engine.process(_submit(offset, Side.SELL, 100, 1))
    sweep = _submit(resting_orders, Side.BUY, 100, resting_orders)

    before = sys.getallocatedblocks()
    batch = engine.process(sweep)
    created = sys.getallocatedblocks() - before

    assert len(batch) == 1 + 2 * resting_orders
    # The batch itself, not one object per event.
    assert created < 20


def test_equal_events_compare_equal_and_fill_ids_can_be_deduplicated() -> None:
    def fills() -> list[Event]:
        engine = Engine()
        engine.process(_submit(1, Side.SELL, 100, 5))
        return list(engine.process(_submit(2, Side.BUY, 100, 5)))

    first, second = fills(), fills()

    assert first == second
    assert len(set(first + second)) == 3
    ids = {event.fill_id for event in first + second if isinstance(event, OrderFilled)}
    assert ids == {FillId(2, 0), FillId(2, 1)}
    assert FillId(2, 0) != (2, 0)


def test_commands_and_events_are_readable_but_not_writable() -> None:
    command = _submit(7, Side.SELL, 100, 5)
    (accepted,) = Engine().process(command)

    assert isinstance(accepted, OrderAccepted)
    assert command.tape_offset == 7
    assert isinstance(command.action, SubmitOrder)
    assert command.action.symbol == "BTCUSDT"
    assert command.action.side is Side.SELL
    assert command.action.price == 100
    assert command.action.quantity == 5
    assert repr(accepted) == (
        "OrderAccepted(order_id=7, symbol='BTCUSDT', side=Side.SELL, price=100, quantity=5, "
        "time_in_force=TimeInForce.GTC, queue_model=QueueModel.PROPORTIONAL)"
    )
    with pytest.raises(AttributeError):
        accepted.price = 1  # type: ignore[misc]


def test_market_commands_are_readable() -> None:
    levels = [
        PriceLevel(side=Side.BUY, price=100, size=5),
        PriceLevel(side=Side.SELL, price=101, size=0),
    ]
    trade = Command(1, Trade(symbol="BTCUSDT", aggressor=Side.SELL, price=100, size=2)).action

    assert isinstance(trade, Trade)
    assert (trade.symbol, trade.aggressor, trade.price, trade.size) == (
        "BTCUSDT",
        Side.SELL,
        100,
        2,
    )
    for message_type in (BookSnapshot, BookUpdate):
        action = Command(1, message_type(symbol="BTCUSDT", levels=levels)).action
        assert isinstance(action, message_type)
        assert action.symbol == "BTCUSDT"
        assert [(level.side, level.price, level.size) for level in action.levels] == [
            (Side.BUY, 100, 5),
            (Side.SELL, 101, 0),
        ]


def test_a_refused_command_raises_and_leaves_the_engine_unchanged() -> None:
    engine = Engine()
    engine.process(_submit(5, Side.SELL, 100, 5))
    output_hash = engine.output_hash

    with pytest.raises(ValueError, match="Tape offset 5 does not follow 5"):
        engine.process(_submit(5, Side.BUY, 100, 5))
    bad_trade = Trade(symbol="BTCUSDT", aggressor=Side.BUY, price=0, size=5)
    with pytest.raises(ValueError, match="price must be positive"):
        engine.process(Command(6, bad_trade))

    assert engine.output_hash == output_hash
    assert len(engine.process(_submit(6, Side.BUY, 100, 5))) == 3


def test_a_market_order_that_would_rest_is_rejected_with_a_reason() -> None:
    order = SubmitOrder(symbol="BTCUSDT", side=Side.BUY, price=None, quantity=5)

    (rejected,) = Engine().process(Command(1, order))

    assert isinstance(rejected, OrderRejected)
    assert rejected.reason is RejectReason.MARKET_ORDER_MUST_BE_IOC


@pytest.mark.parametrize("price", [2**63, 1.5, "100"])
def test_prices_that_are_not_64_bit_integers_are_refused(price: object) -> None:
    with pytest.raises(TypeError):
        SubmitOrder(symbol="BTCUSDT", side=Side.BUY, price=price, quantity=1)  # type: ignore[arg-type]


def test_events_can_be_made_in_python() -> None:
    engine = Engine()
    level = PriceLevel(side=Side.SELL, price=101, size=2)
    [top] = engine.process(Command(0, BookSnapshot(symbol="BTCUSDT", levels=[level])))
    _, fill = engine.process(_submit(1, Side.BUY, 101, 1))

    assert top == TopOfBookChanged(symbol="BTCUSDT", bid=None, ask=level)
    assert fill == OrderFilled(
        fill_id=FillId(1, 0),
        order_id=1,
        symbol="BTCUSDT",
        side=Side.BUY,
        price=101,
        quantity=1,
        remaining=0,
    )
