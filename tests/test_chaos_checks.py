"""The checks that end a chaos run must find every difference, or a pass means nothing."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from meridian.chaos._bots import Submit
from meridian.chaos._checks import (
    duplicate_fills,
    fault_problems,
    order_problems,
    reconciliation_differences,
    seconds_to_recover,
    simulator_differences,
    under_way,
)
from meridian.chaos._records import (
    BookedFill,
    FillRecord,
    GatewayRecords,
    LedgerRecords,
    OrderRecord,
    PositionRecord,
    TradedAmount,
)
from meridian.chaos._results import FaultResult
from meridian.ledger import Reconciliation
from meridian.ledger.reconciliation import (
    BalanceDifference,
    Differences,
    FillDifference,
    PositionDifference,
)
from meridian.marketdata import Side
from meridian.simulator.audit import Audit, PlacedOrder, VenueFill
from meridian.simulator.messages import OrderState

ALICE = UUID(int=1)
BOB = UUID(int=2)
ORDER = UUID(int=10)
START = datetime(2027, 1, 1, tzinfo=UTC)


def at(seconds: float) -> datetime:
    return START + timedelta(seconds=seconds)


def order(
    order_id: UUID = ORDER,
    *,
    status: str = "FILLED",
    filled: str = "2",
    created_at: datetime = START,
    acknowledged_at: datetime | None = START,
) -> OrderRecord:
    return OrderRecord(
        id=order_id,
        account_id=ALICE,
        idempotency_key=f"key-{order_id}",
        status=status,
        quantity=Decimal(2),
        filled_quantity=Decimal(filled),
        created_at=created_at,
        acknowledged_at=acknowledged_at,
    )


def fill(
    name: str = "7-0", *, quantity: str = "2", venue: str = "simulator", filled_at: datetime = START
) -> FillRecord:
    return FillRecord.model_validate(
        {
            "account_id": ALICE,
            "order_id": ORDER,
            "venue": venue,
            "venue_fill_id": name,
            "quantity": quantity,
            "filled_at": filled_at,
        }
    )


def booked(
    name: str = "7-0", *, btc: str = "2", usdt: str = "-200", booked_at: datetime = START
) -> BookedFill:
    return BookedFill(
        account_id=ALICE,
        venue_fill_id=name,
        booked_at=booked_at,
        changes={"BTC": Decimal(btc), "USDT": Decimal(usdt)},
    )


def gateway(
    *,
    orders: list[OrderRecord] | None = None,
    fills: list[FillRecord] | None = None,
    position: str = "2",
) -> GatewayRecords:
    return GatewayRecords(
        unpublished=0,
        orders=[order()] if orders is None else orders,
        fills=[fill()] if fills is None else fills,
        positions=[PositionRecord(account_id=ALICE, symbol="BTCUSDT", quantity=Decimal(position))],
    )


def ledger(
    *, fills: list[BookedFill] | None = None, btc: str = "2", position: str = "2"
) -> LedgerRecords:
    return LedgerRecords(
        fills=[booked()] if fills is None else fills,
        traded=[
            TradedAmount(account_id=ALICE, asset="BTC", amount=Decimal(btc)),
            TradedAmount(account_id=ALICE, asset="USDT", amount=Decimal(-200)),
        ],
        positions=[PositionRecord(account_id=ALICE, symbol="BTCUSDT", quantity=Decimal(position))],
    )


def tape(
    *,
    account_id: UUID = ALICE,
    side: Side = Side.BUY,
    placements: int = 1,
    state: OrderState = OrderState.FILLED,
) -> Audit:
    placed = PlacedOrder(
        account_id=account_id,
        venue_client_order_id=str(ORDER),
        symbol="BTCUSDT",
        side=side,
        quantity=Decimal(2),
        state=state,
    )
    filled = VenueFill(
        account_id=account_id,
        venue_client_order_id=str(ORDER),
        fill_id="7-0",
        symbol="BTCUSDT",
        side=side,
        price=Decimal(100),
        quantity=Decimal(2),
        filled_at=START,
    )
    return Audit(orders=[placed] * placements, fills=[filled])


def test_books_that_match_the_tape_have_no_differences() -> None:
    assert simulator_differences(ALICE, gateway(), ledger(), tape()) == []
    assert duplicate_fills(gateway(), ledger(), tape()) == []


def test_a_fill_the_ledger_misses_is_a_difference() -> None:
    [found] = simulator_differences(ALICE, gateway(), ledger(fills=[]), tape())

    assert found == "Fill 7-0: the Venue has 2 BTC, -200 USDT, the Ledger nothing"


def test_a_fill_only_the_ledger_has_is_a_difference() -> None:
    books = ledger(fills=[booked(), booked("8-0")])

    [found] = simulator_differences(ALICE, gateway(), books, tape())

    assert found == "Fill 8-0: the Venue has nothing, the Ledger 2 BTC, -200 USDT"


def test_a_fill_booked_at_another_price_or_side_is_a_difference() -> None:
    dearer = ledger(fills=[booked(usdt="-201")])

    assert len(simulator_differences(ALICE, gateway(), dearer, tape())) == 1
    assert (
        "-2 BTC, 200 USDT"
        in simulator_differences(ALICE, gateway(), ledger(), tape(side=Side.SELL))[0]
    )


def test_a_holding_that_is_not_the_sum_of_the_fills_is_a_difference() -> None:
    [found] = simulator_differences(ALICE, gateway(), ledger(btc="2.00000001"), tape())

    assert found == "BTC: the Venue's fills add up to 2, the Ledger holds 2.00000001"


def test_a_position_the_gateway_and_the_ledger_disagree_on_is_a_difference() -> None:
    [found] = simulator_differences(ALICE, gateway(position="3"), ledger(), tape())

    assert found == "BTCUSDT: the gateway has a position of 3, the Ledger of 2"


def test_an_order_filled_further_at_the_venue_than_at_the_gateway_is_a_difference() -> None:
    behind = gateway(orders=[order(filled="1")])

    [found] = simulator_differences(ALICE, behind, ledger(), tape())

    assert found == f"Order {ORDER} is filled at the Venue with 2, at the gateway with 1"


def test_an_order_left_open_at_the_venue_is_a_difference() -> None:
    canceled = gateway(orders=[order(status="CANCELED", filled="0")], fills=[], position="0")
    books = LedgerRecords(fills=[], traded=[], positions=[])
    left_open = Audit(orders=tape(state=OrderState.ACCEPTED).orders, fills=[])

    [found] = simulator_differences(ALICE, canceled, books, left_open)

    assert found == f"Order {ORDER} is ACCEPTED at the Venue and CANCELED at the gateway"


def test_an_order_only_the_venue_knows_is_a_difference() -> None:
    nothing = GatewayRecords(unpublished=0, orders=[], fills=[], positions=[])
    books = LedgerRecords(fills=[], traded=[], positions=[])
    stray = Audit(orders=tape(state=OrderState.CANCELED).orders, fills=[])

    [found] = simulator_differences(ALICE, nothing, books, stray)

    assert found == f"Order {ORDER} is CANCELED at the Venue and unknown at the gateway"


def test_fills_of_another_account_do_not_excuse_a_missing_one() -> None:
    found = simulator_differences(ALICE, gateway(), ledger(), tape(account_id=BOB))

    assert any("the Venue has nothing" in each for each in found)


def test_every_difference_of_a_reconciliation_is_passed_on() -> None:
    one, two = Decimal(1), Decimal(2)
    report = Reconciliation(
        id=uuid4(),
        source="venue_api",
        period_started_at=START,
        created_at=START,
        is_clean=False,
        matched_fills=0,
        earlier_fills=0,
        differences=Differences(
            balances=[BalanceDifference("BTC", one, two)],
            fills=[FillDifference("BTCUSDT-1-1", START, {"BTC": one}, None)],
            positions=[PositionDifference("BTCUSDT", one, two)],
        ),
    )

    assert reconciliation_differences(report) == [
        "BTC: the Venue holds 1, the Ledger 2",
        "Fill BTCUSDT-1-1: the Venue has 1 BTC, the Ledger nothing",
        "BTCUSDT: the gateway has a position of 1, the Ledger of 2",
    ]


def test_a_fill_booked_twice_is_a_duplicate() -> None:
    books = ledger(fills=[booked(), booked()])

    assert duplicate_fills(gateway(), books, tape()) == ["Fill 7-0 is booked 2 times"]


def test_an_order_placed_twice_at_the_simulator_is_a_duplicate() -> None:
    assert duplicate_fills(gateway(), ledger(), tape(placements=2)) == [
        f"Order {ORDER} is on the Simulator's Tape 2 times"
    ]


def test_an_order_filled_as_two_orders_of_the_testnet_is_a_duplicate() -> None:
    names = ("BTCUSDT-50-1", "BTCUSDT-50-2", "BTCUSDT-51-3")
    parts = [fill(name, quantity="0.5", venue="binance_testnet") for name in names]

    assert duplicate_fills(gateway(fills=parts[:2]), ledger(), None) == []
    assert duplicate_fills(gateway(fills=parts), ledger(), None) == [
        f"Order {ORDER} filled as 2 orders of the testnet"
    ]


def test_an_order_filled_beyond_its_quantity_is_a_duplicate() -> None:
    twice = gateway(fills=[fill("7-0"), fill("8-0")])

    assert duplicate_fills(twice, ledger(), tape()) == [f"Order {ORDER} over 2 filled with 4"]


def test_a_confirmed_order_must_still_be_there() -> None:
    kept = Submit(ALICE, f"key-{ORDER}", ORDER)
    lost = Submit(ALICE, "key-lost", UUID(int=11))
    never_answered = Submit(ALICE, "key-unanswered")

    assert order_problems([order()], [kept, lost, never_answered], START) == [
        f"Order {lost.order_id} was confirmed to its Bot and is gone"
    ]


def test_an_idempotency_key_must_lead_to_the_order_its_bot_was_told_of() -> None:
    told_another = Submit(ALICE, f"key-{ORDER}", UUID(int=11))

    [found] = order_problems([order()], [told_another], START)

    assert "is gone" in found


def test_only_orders_of_the_run_count_as_foreign() -> None:
    before, during = order(created_at=at(-1)), order(UUID(int=11), created_at=at(1))

    assert order_problems([before, during], [], START) == [
        f"Order {during.id} was submitted by something other than this run's Bots"
    ]


def test_an_order_that_has_not_ended_is_a_problem_and_a_rejected_one_is_not() -> None:
    orders = [order(status="PENDING_SEND"), order(UUID(int=11), status="REJECTED")]
    submits = [Submit(ALICE, each.idempotency_key, each.id) for each in orders]

    assert order_problems(orders, submits, START) == [f"Order {ORDER} is still PENDING_SEND"]


def test_orders_under_way_are_unacknowledged_or_have_an_unbooked_fill() -> None:
    unsent = order(UUID(int=11), acknowledged_at=None)
    sent_later = order(UUID(int=12), acknowledged_at=at(2))
    done = order(UUID(int=13), acknowledged_at=at(0.5))
    not_yet_there = order(UUID(int=14), created_at=at(2), acknowledged_at=None)
    orders = [order(), unsent, sent_later, done, not_yet_there]

    assert under_way(orders, [fill()], [booked(booked_at=at(2))], at(1)) == {
        ORDER,
        unsent.id,
        sent_later.id,
    }
    assert ORDER not in under_way(orders, [fill()], [booked(booked_at=at(0.5))], at(1))


def test_recovery_is_measured_on_orders_from_after_the_repair() -> None:
    records = ([order(created_at=at(3))], [fill()], [booked(booked_at=at(5))], ["simulator"])

    assert seconds_to_recover(*records, at(2), at(9)) == {"simulator": 3}
    assert seconds_to_recover(*records, at(4), at(9)) == {"simulator": None}
    assert seconds_to_recover(*records, at(2), at(4)) == {"simulator": None}


def test_a_venue_that_trades_on_does_not_hide_that_another_is_down() -> None:
    other = UUID(int=11)
    orders = [order(created_at=at(2)), order(other, created_at=at(2))]
    on_testnet = fill("t", venue="binance_testnet").model_copy(update={"order_id": other})
    booked_there = booked("t", booked_at=at(2.1))
    venues = ["simulator", "binance_testnet"]

    down = seconds_to_recover(orders, [on_testnet], [booked_there], venues, at(2), at(9))
    back = seconds_to_recover(
        orders, [on_testnet, fill()], [booked_there, booked(booked_at=at(8))], venues, at(2), at(9)
    )

    assert down == {"binance_testnet": 0.1, "simulator": None}
    assert back == {"binance_testnet": 0.1, "simulator": 6}


def struck(*, under_way: int = 1, simulator: float | None = 1.0) -> FaultResult:
    return FaultResult(
        what="killed it",
        struck_at=START,
        orders_under_way=under_way,
        recovery_seconds_by_venue={"binance_testnet": 0.1, "simulator": simulator},
    )


def test_a_run_must_strike_mid_order_and_trade_again_after_each_repair() -> None:
    assert fault_problems([struck(), struck(under_way=0)]) == []
    assert fault_problems([]) == ["no fault struck"]
    assert "shows nothing" in fault_problems([struck(under_way=0)])[0]
    assert fault_problems([struck(), struck(simulator=None)]) == [
        "simulator did not recover: no Order submitted there after the repair was filled and "
        "booked before the round ended: killed it"
    ]
