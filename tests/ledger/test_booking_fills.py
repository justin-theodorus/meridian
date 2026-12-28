"""Fill events in, balances and positions out."""

from decimal import Decimal
from typing import get_args
from uuid import UUID, uuid4

import psycopg
import pytest
from processes import until

from meridian.bus.events import Symbol
from meridian.ledger import Position

from .service import LedgerService, fill


def test_buy_moves_the_coin_in_and_the_quote_asset_out(
    ledger: LedgerService, account_id: UUID
) -> None:
    ledger.book([fill(account_id, "BUY", "0.1", "60000")])

    assert ledger.holdings(account_id) == {"BTC": Decimal("0.1"), "USDT": Decimal(-6000)}


def test_sell_moves_the_coin_out_and_the_quote_asset_in(
    ledger: LedgerService, account_id: UUID
) -> None:
    ledger.book(
        [
            fill(account_id, "BUY", "2", "3000", symbol="ETHUSDT"),
            fill(account_id, "SELL", "0.5", "3200", symbol="ETHUSDT"),
        ]
    )

    assert ledger.holdings(account_id) == {"ETH": Decimal("1.5"), "USDT": Decimal(-4400)}


@pytest.mark.parametrize("symbol", get_args(Symbol))
def test_every_symbol_on_the_bus_can_be_booked(
    symbol: str, ledger: LedgerService, account_id: UUID
) -> None:
    ledger.book([fill(account_id, "BUY", "1", "10", symbol=symbol)])

    coin = symbol.removesuffix("USDT")
    assert ledger.holdings(account_id) == {coin: Decimal(1), "USDT": Decimal(-10)}


def test_fees_are_taken_in_the_asset_the_venue_charged(
    ledger: LedgerService, account_id: UUID
) -> None:
    ledger.book(
        [
            fill(account_id, "BUY", "1", "100", fee="0.001", fee_asset="BTC"),
            fill(account_id, "BUY", "1", "100", fee="0.02", fee_asset="BNB"),
            fill(account_id, "SELL", "1", "100", fee="0.1", fee_asset="USDT"),
            fill(account_id, "SELL", "0.5", "100", fee="-0.03", fee_asset="USDT"),
        ]
    )

    balances = ledger.balances(account_id)
    assert {asset: (each.holding, each.fees) for asset, each in balances.items()} == {
        "BTC": (Decimal("0.499"), Decimal("0.001")),
        "BNB": (Decimal("-0.02"), Decimal("0.02")),
        "USDT": (Decimal("-50.07"), Decimal("0.07")),
    }


# Worked by hand: (side, quantity, price) fills, then realized P&L, quantity and Average cost.
@pytest.mark.parametrize(
    ("fills", "realized_pnl", "quantity", "average_cost"),
    [
        pytest.param([("BUY", "1", "100"), ("BUY", "3", "200")], "0", "4", "175", id="buys"),
        pytest.param(
            # Average cost (100 + 600) / 4 = 175, not the first lot's 100: 2 x (190 - 175) = 30.
            [("BUY", "1", "100"), ("BUY", "3", "200"), ("SELL", "2", "190")],
            *("30", "2", "175"),
            id="sale-is-measured-against-the-average-not-the-first-lot",
        ),
        pytest.param(
            # 10 is lost on the sale, then (2 x 100 + 2 x 120) / 4 = 110.
            [("BUY", "3", "100"), ("SELL", "1", "90"), ("BUY", "2", "120")],
            *("-10", "4", "110"),
            id="buying-after-a-sale-averages-with-what-is-left",
        ),
        pytest.param(
            [("BUY", "1", "100"), ("SELL", "1", "150"), ("BUY", "1", "300")],
            *("50", "1", "300"),
            id="selling-everything-forgets-the-old-cost",
        ),
        pytest.param(
            # 770 received for what cost 701, and sevenths of 701 cannot be written down exactly.
            [
                *[("BUY", "6", "100"), ("BUY", "1", "101")],
                *[("SELL", "3", "110"), ("SELL", "3", "110"), ("SELL", "1", "110")],
            ],
            *("69", "0", None),
            id="partial-sales-leave-no-rounding-behind",
        ),
        pytest.param(
            # The part beyond the position is a new one, at the price it was sold for.
            [("BUY", "1", "100"), ("SELL", "3", "130")],
            *("30", "-2", "130"),
            id="sale-beyond-the-position",
        ),
        pytest.param(
            [("SELL", "2", "130"), ("BUY", "1", "120"), ("BUY", "3", "100")],
            *("40", "2", "100"),
            id="buying-back-more-than-was-sold",
        ),
    ],
)
def test_realized_pnl_is_measured_against_average_cost(
    fills: list[tuple[str, str, str]],
    realized_pnl: str,
    quantity: str,
    average_cost: str | None,
    ledger: LedgerService,
    account_id: UUID,
) -> None:
    ledger.book([fill(account_id, *each) for each in fills])

    assert ledger.balances(account_id)["USDT"].realized_pnl == Decimal(realized_pnl)
    assert ledger.positions(account_id) == {
        "BTCUSDT": Position(
            "BTCUSDT", Decimal(quantity), None if average_cost is None else Decimal(average_cost)
        )
    }


def test_fees_stay_out_of_average_cost_and_realized_pnl(
    ledger: LedgerService, account_id: UUID
) -> None:
    ledger.book(
        [
            fill(account_id, "BUY", "1", "100", fee="5", fee_asset="USDT"),
            fill(account_id, "SELL", "0.5", "120", fee="0.1", fee_asset="BTC"),
        ]
    )

    assert ledger.balances(account_id)["USDT"].realized_pnl == Decimal(10)
    assert ledger.positions(account_id)["BTCUSDT"].average_cost == Decimal(100)


def test_symbols_and_accounts_have_their_own_average_cost(
    ledger: LedgerService, account_id: UUID
) -> None:
    other = uuid4()
    ledger.book(
        [
            fill(account_id, "BUY", "1", "100"),
            fill(account_id, "BUY", "1", "10", symbol="ETHUSDT"),
            fill(other, "BUY", "1", "500"),
        ]
    )

    assert {s: p.average_cost for s, p in ledger.positions(account_id).items()} == {
        "BTCUSDT": Decimal(100),
        "ETHUSDT": Decimal(10),
    }
    assert ledger.positions(other)["BTCUSDT"].average_cost == Decimal(500)


def test_largest_fill_the_gateway_can_record_is_booked_exactly(
    ledger: LedgerService, account_id: UUID
) -> None:
    most = "9999999999.99999999"
    ledger.book([fill(account_id, "BUY", most, most)])

    assert ledger.holdings(account_id) == {
        "BTC": Decimal(most),
        "USDT": Decimal("-99999999999999999800.0000000000000001"),
    }


def test_redelivered_fill_is_booked_once(ledger: LedgerService, account_id: UUID) -> None:
    first, second = fill(account_id, "BUY", "1", "100"), fill(account_id, "SELL", "1", "110")

    ledger.book([first, first, second, first, second])

    assert ledger.holdings(account_id) == {"BTC": Decimal(0), "USDT": Decimal(10)}
    assert ledger.balances(account_id)["USDT"].realized_pnl == Decimal(10)


def test_fill_is_booked_the_same_with_and_without_the_maker_flag(
    ledger: LedgerService, account_id: UUID
) -> None:
    flagged = fill(account_id, "BUY", "1", "100").model_copy(update={"is_maker": True})
    unflagged = flagged.model_dump_json(exclude={"is_maker"}).encode()
    old = fill(account_id, "SELL", "1", "110").model_dump_json(exclude={"is_maker"}).encode()

    ledger.book([flagged])
    ledger.deliver_raw(account_id, unflagged)
    ledger.deliver_raw(account_id, old)
    ledger.wait_until_caught_up()

    assert ledger.holdings(account_id) == {"BTC": Decimal(0), "USDT": Decimal(10)}
    assert ledger.entry_count(account_id) == 2


def test_ledger_killed_while_booking_catches_up_without_double_booking(
    ledger: LedgerService, account_id: UUID
) -> None:
    ledger.book([fill(account_id, "BUY", "1", "100")])

    # Holding the position stops the Ledger partway through booking the next fill.
    with psycopg.connect(ledger.database.owner) as holder:
        holder.execute(
            "SELECT 1 FROM positions WHERE owner_account_id = %s FOR UPDATE", (account_id,)
        )
        ledger.deliver([fill(account_id, "BUY", "1", "100", fee="0.5") for _ in range(20)])
        until(
            lambda: bool(
                ledger.query(
                    "SELECT 1 FROM pg_stat_activity WHERE usename = 'ledger_app' "
                    "AND datname = current_database() AND wait_event_type = 'Lock'"
                )
            ),
            "the Ledger is booking a fill",
        )
        ledger.kill()
    assert ledger.entry_count(account_id) == 1

    ledger.start()
    ledger.wait_until_caught_up()

    assert ledger.entry_count(account_id) == 21
    assert ledger.holdings(account_id) == {"BTC": Decimal(21), "USDT": Decimal(-2110)}
