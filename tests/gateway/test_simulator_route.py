"""Simulator-routed Orders end to end: a gateway, a live Simulator process and a fake Binance."""

import shutil
from collections.abc import Iterator, Mapping
from pathlib import Path

import psycopg
import pytest
from fake_binance import trade

from meridian.gateway import GatewaySettings
from meridian.gateway._order_router import OrderRouter
from meridian.gateway.simulator_venue import SimulatorVenue
from meridian.gateway.venue import (
    FillReported,
    Venue,
    VenueAdapter,
    VenueOrder,
    VenueOrderRef,
    VenueUpdate,
)

from .binance_trading import exposure, recorded_fills, wait_for, wait_until
from .conftest import MASTER_KEY, GatewayDatabaseUrls, RunGateway
from .killed_gateway import KillPoint, submit_and_kill
from .live_simulator import LiveSimulator, live_simulator


@pytest.fixture(autouse=True)
def _retry_quickly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("meridian.gateway._order_router.RETRY_SECONDS", 0.05)


@pytest.fixture
def simulator(tmp_path: Path) -> Iterator[LiveSimulator]:
    with live_simulator(tmp_path / "tape") as simulator:
        yield simulator


@pytest.fixture
def venues() -> Mapping[Venue, VenueAdapter]:
    return {}


@pytest.fixture
def gateway_settings(database: GatewayDatabaseUrls, simulator: LiveSimulator) -> GatewaySettings:
    return GatewaySettings(
        database_url=database.app, master_key=MASTER_KEY, simulator_url=simulator.url
    )


def limit(side: str, price: str, quantity: str) -> dict[str, str]:
    return {
        "symbol": "BTCUSDT",
        "side": side,
        "type": "LIMIT",
        "price": price,
        "quantity": quantity,
    }


def test_order_fills_in_the_live_simulator_and_moves_exposure(
    run_gateway: RunGateway, simulator: LiveSimulator, database: GatewayDatabaseUrls
) -> None:
    with simulator.running(), run_gateway() as [trader]:
        ref = trader.place(limit("BUY", "101", "3"))
        wait_for(trader, ref, "PARTIALLY_FILLED", "2")
        assert exposure(database, ref) == ("2", "1", "0")

        # Sellers now trade below the rest of the Order, so the market went through it.
        simulator.send_market(trade("BTCUSDT", 1, price="100.5", size="0.1"))
        wait_for(trader, ref, "FILLED", "3")

    assert exposure(database, ref) == ("3", "0", "0")
    fills = recorded_fills(database, ref)
    assert [(fill["price"], fill["quantity"], fill["fee"]) for fill in fills] == [
        (101, 2, 0),
        (101, 1, 0),
    ]


def test_accounts_trade_with_each_other(
    run_gateway: RunGateway, simulator: LiveSimulator, database: GatewayDatabaseUrls
) -> None:
    with simulator.running(), run_gateway("alice", "bob") as [alice, bob]:
        sell = alice.place(limit("SELL", "100.5", "1"))
        wait_for(alice, sell, "ACCEPTED")
        buy = bob.place(limit("BUY", "100.5", "1"))
        wait_for(bob, buy, "FILLED", "1")
        wait_for(alice, sell, "FILLED", "1")

    assert exposure(database, buy) == ("1", "0", "0")
    assert exposure(database, sell) == ("-1", "0", "0")


def test_exposure_is_saved_in_the_transaction_of_the_fill(
    run_gateway: RunGateway, simulator: LiveSimulator, database: GatewayDatabaseUrls
) -> None:
    with simulator.running(), run_gateway() as [trader]:
        ref = trader.place(limit("BUY", "101", "2"))
        wait_for(trader, ref, "FILLED", "2")

    with psycopg.connect(database.owner) as connection:
        # xmin is the transaction that wrote the row.
        written_by = connection.execute(
            "SELECT fills.xmin::text, exposures.xmin::text FROM fills "
            "JOIN exposures USING (account_id) WHERE order_id = %s AND symbol = 'BTCUSDT'",
            (ref.venue_client_order_id,),
        ).fetchall()
    [(fill_transaction, exposure_transaction)] = written_by
    assert fill_transaction == exposure_transaction


def test_cancel_ends_a_resting_order(
    run_gateway: RunGateway, simulator: LiveSimulator, database: GatewayDatabaseUrls
) -> None:
    with simulator.running(), run_gateway() as [trader]:
        ref = trader.place(limit("BUY", "90", "1"))
        wait_for(trader, ref, "ACCEPTED")
        assert trader.cancel(ref).is_success
        wait_for(trader, ref, "CANCELED", "0")

    assert exposure(database, ref) == ("0", "0", "0")


@pytest.mark.parametrize(
    "kind", [{"type": "MARKET"}, {"type": "LIMIT", "price": "101", "time_in_force": "IOC"}]
)
def test_what_an_immediate_order_cannot_fill_expires(
    run_gateway: RunGateway,
    simulator: LiveSimulator,
    database: GatewayDatabaseUrls,
    kind: dict[str, str],
) -> None:
    with simulator.running(), run_gateway() as [trader]:
        ref = trader.place({"symbol": "BTCUSDT", "side": "BUY", "quantity": "3", **kind})
        wait_for(trader, ref, "EXPIRED", "2")

    assert exposure(database, ref) == ("2", "0", "0")


def test_order_the_simulator_refuses_is_rejected_with_its_reason(
    run_gateway: RunGateway, simulator: LiveSimulator
) -> None:
    with simulator.running(), run_gateway() as [trader]:
        simulator.lose_book()
        order = wait_for(trader, trader.place(limit("BUY", "101", "1")), "REJECTED")

    assert "no current book for BTCUSDT" in order["reason"]


def test_fills_repeated_by_a_recovered_simulator_are_recorded_once(
    run_gateway: RunGateway, simulator: LiveSimulator, database: GatewayDatabaseUrls
) -> None:
    with simulator.running(), run_gateway() as [trader]:
        first = trader.place(limit("BUY", "101", "1"))
        wait_for(trader, first, "FILLED", "1")
    recorded = recorded_fills(database, first)

    with simulator.running():
        # The new Simulator does not know what the old one had delivered.
        assert simulator.pending_fill_ids() == [fill["venue_fill_id"] for fill in recorded]
        # Nor does this gateway, as on a database from before cursors were saved.
        with psycopg.connect(database.owner) as connection:
            connection.execute("DELETE FROM venue_cursors")
        with run_gateway() as [trader]:
            # Delivered in order, so once this one fills the repeated fill has been dealt with.
            second = trader.place(limit("BUY", "101", "1"))
            wait_for(trader, second, "FILLED", "1")
            assert trader.progress(first) == ("FILLED", "1")

    assert recorded_fills(database, first) == recorded
    assert exposure(database, first) == ("2", "0", "0")


@pytest.fixture
def seen_fills(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The Venue fill IDs of every fill that a gateway was given, repeats too."""
    seen: list[str] = []
    record = OrderRouter._record

    async def note_and_record(router: OrderRouter, venue: Venue, update: VenueUpdate) -> None:
        if isinstance(update, FillReported):
            seen.append(update.venue_fill_id)
        await record(router, venue, update)

    monkeypatch.setattr(OrderRouter, "_record", note_and_record)
    return seen


def saved_cursors(database: GatewayDatabaseUrls) -> list[tuple[object, ...]]:
    with psycopg.connect(database.owner) as connection:
        return connection.execute("SELECT venue, position, tape_id FROM venue_cursors").fetchall()


def test_gateway_and_simulator_that_restart_together_go_on_where_they_were(
    run_gateway: RunGateway,
    simulator: LiveSimulator,
    database: GatewayDatabaseUrls,
    seen_fills: list[str],
) -> None:
    with simulator.running(), run_gateway() as [trader]:
        first = trader.place(limit("BUY", "101", "1"))
        wait_for(trader, first, "FILLED", "1")
        wait_until(lambda: bool(saved_cursors(database)), "the cursor is saved")
    seen_fills.clear()

    with simulator.running(), run_gateway() as [trader]:
        second = trader.place(limit("BUY", "101", "1"))
        wait_for(trader, second, "FILLED", "1")

    assert seen_fills == [fill["venue_fill_id"] for fill in recorded_fills(database, second)]


def test_a_simulator_with_another_tape_is_refused_loudly(
    run_gateway: RunGateway,
    simulator: LiveSimulator,
    database: GatewayDatabaseUrls,
    seen_fills: list[str],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with simulator.running(), run_gateway() as [trader]:
        wait_for(trader, trader.place(limit("BUY", "101", "1")), "FILLED", "1")
        wait_until(lambda: bool(saved_cursors(database)), "the cursor is saved")
    before = saved_cursors(database)
    seen_fills.clear()
    shutil.rmtree(tmp_path / "tape")

    with simulator.running(), run_gateway() as [trader]:
        trader.place(limit("BUY", "101", "1"))
        wait_until(lambda: "the cursor is of another Tape" in caplog.text, "the mismatch is logged")

    assert "docs/runbooks/README.md" in caplog.text
    assert not seen_fills
    assert saved_cursors(database) == before


def test_running_gateway_follows_a_simulator_that_was_killed(
    run_gateway: RunGateway, simulator: LiveSimulator, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as [trader]:
        with simulator.running():
            resting = trader.place(limit("SELL", "100.5", "2"))
            wait_for(trader, resting, "ACCEPTED")
            before = trader.place(limit("BUY", "100.5", "1"))
            wait_for(trader, before, "FILLED", "1")
        with simulator.running():
            after = trader.place(limit("BUY", "100.5", "1"))
            wait_for(trader, after, "FILLED", "1")
            wait_for(trader, resting, "FILLED", "2")

    assert len(recorded_fills(database, resting)) == 2
    assert exposure(database, resting) == ("0", "0", "0")


# Send recovery


def test_order_committed_by_a_gateway_killed_before_the_send_is_placed_once(
    run_gateway: RunGateway, simulator: LiveSimulator, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as [trader]:
        pass
    body = limit("BUY", "101", "1")
    assert submit_and_kill(database.app, trader, KillPoint.BEFORE_SEND, key="k", body=body) is None

    with simulator.running(), run_gateway() as [trader]:
        ref = trader.ref(trader.submit(body, key="k").json()["id"])
        wait_for(trader, ref, "FILLED", "1")
        assert len(trader.list()) == 1

    assert len(recorded_fills(database, ref)) == 1


def test_order_the_simulator_already_holds_is_not_sent_again(
    run_gateway: RunGateway,
    simulator: LiveSimulator,
    database: GatewayDatabaseUrls,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with run_gateway() as [trader]:
        pass
    # Resting, because a fill could tell the gateway by itself that the Order was placed.
    held = submit_and_kill(
        database.app,
        trader,
        KillPoint.BEFORE_ACKNOWLEDGEMENT,
        key="k",
        body=limit("BUY", "90", "1"),
    )
    assert held is not None
    # Recovered after the first, so once it fills the first has been dealt with.
    later_body = limit("BUY", "101", "1")
    submit_and_kill(database.app, trader, KillPoint.BEFORE_SEND, key="later", body=later_body)

    with simulator.running():
        simulator.submit(held)
        sent: list[VenueOrderRef] = []
        submit = SimulatorVenue.submit

        async def record_submit(venue: SimulatorVenue, order: VenueOrder) -> None:
            sent.append(order.ref)
            await submit(venue, order)

        monkeypatch.setattr(SimulatorVenue, "submit", record_submit)
        with run_gateway() as [trader]:
            later = trader.ref(trader.submit(later_body, key="later").json()["id"])
            wait_for(trader, later, "FILLED", "1")
            assert trader.progress(held.ref) == ("ACCEPTED", "0")
            assert sent == [later]
            simulator.send_market(trade("BTCUSDT", 1, price="89", size="0.1"))
            wait_for(trader, held.ref, "FILLED", "1")

    assert len(recorded_fills(database, held.ref)) == 1
    assert exposure(database, held.ref) == ("2", "0", "0")


def test_submit_of_a_killed_gateway_that_arrives_after_the_resend_places_nothing(
    run_gateway: RunGateway, simulator: LiveSimulator, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as [trader]:
        pass
    body = limit("BUY", "90", "1")
    late = submit_and_kill(
        database.app, trader, KillPoint.BEFORE_ACKNOWLEDGEMENT, key="k", body=body
    )
    assert late is not None

    with simulator.running(), run_gateway() as [trader]:
        wait_for(trader, late.ref, "ACCEPTED")
        simulator.submit(late)
        simulator.send_market(trade("BTCUSDT", 1, price="89", size="0.1"))
        wait_for(trader, late.ref, "FILLED", "1")

    assert len(recorded_fills(database, late.ref)) == 1
    assert exposure(database, late.ref) == ("1", "0", "0")
