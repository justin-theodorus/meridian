"""The live Simulator through its Venue interface, fed by a fake Binance on localhost."""

import asyncio
import contextlib
import errno
import os
import signal
from collections.abc import Callable, Coroutine
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import httpx
import market_tape
import pytest
from fake_binance import FakeBinance, depth_update, trade
from simulator_session import (
    ALICE,
    BOB,
    TIMEOUT_SECONDS,
    Session,
    config_for,
    fills,
    ioc,
    limit,
    market,
    running,
    start_process,
    submit_until_refused,
    take,
    until_up,
)

from meridian.engine import QueueModel
from meridian.gateway.simulator_venue import SimulatorVenue
from meridian.gateway.venue import (
    CancelReported,
    ExpiryReported,
    FillReported,
    OrderType,
    Side,
    Symbol,
    UnknownOrderError,
    VenueOrderRef,
    VenueRejectedError,
)
from meridian.marketdata import BookSnapshot
from meridian.marketdata import Side as MarketSide
from meridian.simulator.core import ConflictError, Simulator
from meridian.simulator.service import SimulatorConfig, serve
from meridian.simulator.tape_codec import SubmitCommand, decode_order_command
from meridian.tape import read_tape


def tape_submits(tape: Path) -> dict[str, int]:
    """Each submit's Tape offset by its Venue client order ID."""
    found = {}
    for record in read_tape(tape):
        if record.record_type >= 256:
            command = decode_order_command(record.record_type, record.payload)
            if isinstance(command, SubmitCommand):
                found[command.venue_client_order_id] = record.offset
    return found


def summary(fill: FillReported) -> tuple[str, str, str]:
    return fill.ref.venue_client_order_id, f"{fill.price:f}", f"{fill.quantity.normalize():f}"


def run(scenario: Callable[[], Coroutine[None, None, None]]) -> None:
    asyncio.run(scenario())


def test_an_order_fills_against_live_market_liquidity(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape") as session:
            order = limit(ALICE, "buy", Side.BUY, "101", "3")
            await session.venue.submit(order)
            (taken,) = await fills(session.venue, 1)
            partly = await session.state(order.ref)
            # Sellers now trade below the rest of the order, so the market went through it.
            session.binance.send(trade("BTCUSDT", 1, price="100.5", size="0.1"))
            rested = (await fills(session.venue, 2))[-1]

            assert (taken.price, taken.quantity) == (Decimal(101), Decimal(2))
            assert (taken.fee, taken.fee_asset) == (Decimal(0), "USDT")
            assert partly["state"] == "PARTIALLY_FILLED"
            assert Decimal(partly["filled_quantity"]) == 2
            assert (rested.price, rested.quantity) == (Decimal(101), Decimal(1))
            assert (await session.state(order.ref))["state"] == "FILLED"

    run(scenario)


def test_the_live_feed_moves_the_book_orders_meet(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape") as session:
            session.binance.send(
                '{"stream": "btcusdt@trade", "data": {}}',  # Ignored.
                depth_update("BTCUSDT", 102, 102, bids=[], asks=[("101", "0"), ("102", "5")]),
                # Goes through the probe order at 1, which shows that the update has arrived.
                trade("BTCUSDT", 1, price="0.5", size="0.1"),
            )
            await fills(session.venue, 1)
            await session.venue.submit(limit(ALICE, "buy", Side.BUY, "105", "1"))
            fill = (await fills(session.venue, 2))[-1]

            assert summary(fill) == ("buy", "102.00000000", "1")

    run(scenario)


def test_orders_of_two_accounts_fill_each_other(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape") as session:
            await session.venue.submit(limit(ALICE, "sell", Side.SELL, "100.5", "2"))
            await session.venue.submit(limit(BOB, "buy", Side.BUY, "100.7", "0.5"))
            bought, sold = await fills(session.venue, 2)

            assert summary(bought) == ("buy", "100.50000000", "0.5")
            assert summary(sold) == ("sell", "100.50000000", "0.5")
            assert (bought.ref.account_id, sold.ref.account_id) == (BOB, ALICE)
            assert bought.venue_fill_id != sold.venue_fill_id
            assert await session.balances(BOB) == {"BTC": Decimal("0.5"), "USDT": Decimal("-50.25")}
            assert await session.balances(ALICE) == {
                "BTC": Decimal("-0.5"),
                "USDT": Decimal("50.25"),
            }
            assert await session.balances(UUID(int=3)) == {}

    run(scenario)


def test_an_acknowledged_order_is_on_the_tape_and_names_its_fills(tmp_path: Path) -> None:
    tape = tmp_path / "tape"

    async def scenario() -> None:
        async with running(tape) as session:
            await session.venue.submit(limit(ALICE, "sell", Side.SELL, "100.5"))
            assert "sell" in tape_submits(tape)
            await session.venue.submit(limit(BOB, "buy", Side.BUY, "100.5"))
            cause = tape_submits(tape)["buy"]
            session.binance.send(trade("BTCUSDT", 1, price="0.5", size="0.1"))
            matched = await fills(session.venue, 3)

            assert [fill.venue_fill_id for fill in matched[:2]] == [f"{cause}-0", f"{cause}-1"]
            trade_offsets = [r.offset for r in read_tape(tape) if r.record_type == 18]
            assert matched[2].venue_fill_id == f"{trade_offsets[-1]}-0"

    run(scenario)


def test_two_symbols_report_their_updates_in_tape_order_and_a_hash_each(tmp_path: Path) -> None:
    tape = tmp_path / "tape"

    async def scenario() -> None:
        async with running(tape) as session:
            orders = [
                replace(limit(ALICE, f"o{n}", Side.BUY, "101", "0.01"), symbol=symbol)
                for n, symbol in enumerate(list(Symbol) * 50)
            ]
            await asyncio.gather(*(session.venue.submit(order) for order in orders))
            matched = await fills(session.venue, len(orders))

            offsets = [int(fill.venue_fill_id.split("-")[0]) for fill in matched]
            assert offsets == sorted(
                tape_submits(tape)[order.ref.venue_client_order_id] for order in orders
            )
            progress = (await session.http.get("/v1/progress")).raise_for_status().json()

        assert progress["matched_to"] == progress["tape_end"]
        assert set(progress["symbols"]) == {"BTCUSDT", "ETHUSDT"}
        hashes = {symbol: each["output_hash"] for symbol, each in progress["symbols"].items()}
        assert hashes["BTCUSDT"] != hashes["ETHUSDT"]
        with Simulator.open(tape, list(Symbol)) as restarted:
            again = restarted.progress().symbols
            assert {symbol: each.output_hash for symbol, each in again.items()} == hashes

    run(scenario)


def test_a_command_that_cannot_reach_the_tape_is_neither_matched_nor_acknowledged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object) -> None:
        raise OSError(errno.EIO, "Input/output error")

    async def scenario() -> None:
        async with running(tmp_path / "tape") as session:
            await session.venue.submit(limit(ALICE, "sell", Side.SELL, "100.5"))
            reader = asyncio.create_task(take(session.venue, 1))
            await asyncio.sleep(0.05)
            monkeypatch.setattr(os, "fsync", fail)

            with pytest.raises(httpx.HTTPError):
                await session.venue.submit(limit(BOB, "buy", Side.BUY, "100.5"))
            with pytest.raises(ExceptionGroup) as stopped:
                await session.service
            # The service is gone, though its sockets last as long as the test's process.
            assert not reader.done()
            reader.cancel()

            assert "SimulatorStoppedError" in repr(stopped.value.exceptions)

    run(scenario)


def test_orders_submitted_together_are_all_placed(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape") as session:
            orders = [limit(ALICE, f"o{n}", Side.SELL, "100.5", "1") for n in range(200)]
            await asyncio.gather(*(session.venue.submit(order) for order in orders))
            await session.venue.submit(limit(BOB, "sweep", Side.BUY, "100.5", "200"))

            matched = await fills(session.venue, 400)
            assert {f.ref for f in matched} == {o.ref for o in orders} | {matched[0].ref}
            assert len({f.venue_fill_id for f in matched}) == 400

    run(scenario)


def test_lookup_returns_the_state_or_not_found(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape") as session:
            order = limit(ALICE, "sell", Side.SELL, "100.5", "2")

            assert not await session.venue.has_order(order)
            await session.venue.submit(order)
            assert await session.venue.has_order(order)
            assert (await session.state(order.ref))["state"] == "ACCEPTED"
            # Another Account's order with the same ID is another order.
            assert not await session.venue.has_order(limit(BOB, "sell", Side.SELL, "100.5"))

    run(scenario)


def test_a_submit_overtaken_by_a_lookup_never_arrives(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape") as session:
            order = limit(ALICE, "sell", Side.SELL, "100.5")
            url = str(session.http.base_url)
            async with SimulatorVenue(url) as killed_gateway, SimulatorVenue(url) as other:
                assert not await other.has_order(order)
                assert not await session.venue.has_order(order)

                for late in (killed_gateway, other):
                    with pytest.raises(httpx.HTTPStatusError, match="409"):
                        await late.submit(order)
                assert not await session.venue.has_order(order)
                await session.venue.submit(order)
                assert await session.venue.has_order(order)

    run(scenario)


def test_requests_never_go_through_a_proxy_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape") as session:
            for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
                monkeypatch.setenv(name, "http://127.0.0.1:9")  # Nothing listens there.
            for name in ("NO_PROXY", "no_proxy"):
                monkeypatch.delenv(name, raising=False)
            async with SimulatorVenue(str(session.http.base_url)) as venue:
                await venue.submit(limit(ALICE, "buy", Side.BUY, "50"))

    run(scenario)


def test_a_repeated_submit_places_one_order(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape") as session:
            order = limit(ALICE, "sell", Side.SELL, "100.5")
            await asyncio.gather(*(session.venue.submit(order) for _ in range(5)))
            await session.venue.submit(limit(BOB, "buy", Side.BUY, "100.5", "3"))
            await fills(session.venue, 2)
            # Its ID stays taken after it filled.
            await session.venue.submit(order)

            assert (await session.state(order.ref))["state"] == "FILLED"
            assert await session.balances(ALICE) == {"BTC": Decimal(-1), "USDT": Decimal("100.5")}
            with pytest.raises(httpx.HTTPStatusError, match="409"):
                await session.venue.submit(replace(order, quantity=Decimal(9)))

    run(scenario)


def test_cancel_ends_an_open_order_once(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape") as session:
            order = limit(ALICE, "sell", Side.SELL, "100.5", "2")
            await session.venue.submit(order)
            await session.venue.submit(limit(BOB, "buy", Side.BUY, "100.5", "1"))
            await asyncio.gather(*(session.venue.cancel(order.ref, order.symbol) for _ in range(3)))
            *_, canceled = await take(session.venue, 3)
            await session.venue.cancel(order.ref, order.symbol)
            await session.venue.submit(limit(BOB, "late", Side.BUY, "100.5", "1"))

            assert canceled == CancelReported(order.ref)
            assert (await session.state(order.ref))["state"] == "CANCELED"
            assert Decimal((await session.state(order.ref))["filled_quantity"]) == 1
            late = VenueOrderRef(BOB, "late")
            assert (await session.state(late))["state"] == "ACCEPTED"
            with pytest.raises(UnknownOrderError):
                await session.venue.cancel(VenueOrderRef(BOB, "unknown"), Symbol.BTCUSDT)

    run(scenario)


def test_a_market_order_walks_the_book_and_expires_what_is_left(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape") as session:
            await session.venue.submit(limit(BOB, "sell", Side.SELL, "105", "1"))
            order = market(ALICE, "buy", Side.BUY, "5")
            await session.venue.submit(order)
            *matched, expired = await take(session.venue, 4)

            assert [summary(fill) for fill in matched if isinstance(fill, FillReported)] == [
                ("buy", "101.00000000", "2"),
                ("buy", "105.00000000", "1"),
                ("sell", "105.00000000", "1"),
            ]
            assert expired == ExpiryReported(order.ref)
            state = await session.state(order.ref)
            assert state["state"] == "EXPIRED"
            assert state["price"] is None
            assert Decimal(state["filled_quantity"]) == 3
            # Safe to repeat, and too late to cancel.
            await session.venue.submit(order)
            await session.venue.cancel(order.ref, order.symbol)
            assert (await session.state(order.ref))["state"] == "EXPIRED"

    run(scenario)


def test_an_ioc_order_never_rests(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape") as session:
            missed, partly, filled = (
                ioc(ALICE, "missed", Side.BUY, "100.5"),
                ioc(ALICE, "partly", Side.BUY, "101", "4"),
                ioc(ALICE, "filled", Side.SELL, "100"),
            )
            await session.venue.submit(missed)
            await session.venue.submit(limit(BOB, "sell", Side.SELL, "100.5"))
            await session.venue.submit(partly)
            await session.venue.submit(filled)
            updates = await take(session.venue, 6)

            assert updates[0] == ExpiryReported(missed.ref)
            assert updates[4] == ExpiryReported(partly.ref)
            assert [type(update) for update in updates].count(ExpiryReported) == 2
            assert (await session.state(filled.ref))["state"] == "FILLED"

    run(scenario)


def test_orders_it_cannot_match_are_rejected_with_a_reason(tmp_path: Path) -> None:
    good = limit(ALICE, "order", Side.BUY, "100")

    async def scenario() -> None:
        async with running(tmp_path / "tape") as session:
            for order, reason in [
                (replace(good, type=OrderType.MARKET, price=None), "MARKET GTC"),
                (replace(good, price=None), "a limit order needs a price"),
                (replace(market(ALICE, "order", Side.BUY), price=Decimal(1)), "takes none"),
                (replace(good, price=Decimal(0)), "price is out of range"),
                (replace(good, quantity=Decimal(10) ** 12), "quantity is out of range"),
                (replace(good, quantity=Decimal("1e-9")), "8 decimal places"),
            ]:
                with pytest.raises(VenueRejectedError, match=reason):
                    await session.venue.submit(order)
            assert not await session.venue.has_order(good)

    run(scenario)


def test_orders_are_rejected_while_the_book_is_out_of_sync(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape", is_synced=False) as session:
            with pytest.raises(VenueRejectedError, match="no current book for BTCUSDT"):
                await session.venue.submit(limit(ALICE, "early", Side.BUY, "100"))
            await session.sync_books()
            await session.venue.submit(limit(ALICE, "synced", Side.BUY, "100"))

            session.binance.refuse_snapshots = [(503, {})] * 1000
            session.binance.send(depth_update("BTCUSDT", 110, 110))
            with pytest.raises(VenueRejectedError, match="no current book for BTCUSDT"):
                await submit_until_refused(session)
            eth = replace(limit(ALICE, "eth", Side.BUY, "50"), symbol=Symbol.ETHUSDT)
            await session.venue.submit(eth)

    run(scenario)


def test_orders_are_rejected_while_binance_is_unreachable(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape") as session:
            session.binance.is_refusing_streams = True
            session.binance.disconnect()
            with pytest.raises(VenueRejectedError, match="no current book for BTCUSDT"):
                await submit_until_refused(session)

            session.binance.is_refusing_streams = False
            session.binance.streams_requested.clear()
            async with asyncio.timeout(TIMEOUT_SECONDS):
                while not session.binance.streams_requested:
                    await asyncio.sleep(0.01)
                # The next update follows the last one, so the book was right all along.
                order = limit(ALICE, "back", Side.BUY, "50")
                session.binance.send(depth_update("BTCUSDT", 102, 102))
                await session.submit_once_synced(order)

    run(scenario)


def test_a_lookup_never_confirms_an_order_that_is_not_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = SubmitCommand(ALICE, "order", "BTCUSDT", MarketSide.BUY, 5_000_000_000, 100_000_000)
    synced: list[int] = []
    fsync = os.fsync

    def record_fsync(fd: int) -> None:
        fsync(fd)
        synced.append(fd)

    async def scenario() -> None:
        with Simulator.open(tmp_path / "tape", ["BTCUSDT"]) as simulator:
            simulator.append_market([BookSnapshot("BTCUSDT", 0, 1, ())], 0)
            await asyncio.sleep(0.01)
            monkeypatch.setattr(os, "fsync", record_fsync)
            synced.clear()

            async def look_up() -> tuple[object, int]:
                found = await simulator.look_up((ALICE, "order"))
                return found, len(synced)

            # Every order of arrival: before the submit, in the same turn and after it.
            before = asyncio.create_task(look_up())
            submit = asyncio.create_task(simulator.submit(command))
            after = asyncio.create_task(look_up())
            for found, fsyncs in (await before, await after):
                assert fsyncs > 0 or isinstance(found, str)
            with contextlib.suppress(ConflictError):  # The first lookup may have shut it out.
                await submit

    run(scenario)


def test_a_reader_resumes_after_what_was_dealt_with(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape") as session:
            await session.venue.submit(limit(ALICE, "sell", Side.SELL, "100.5", "3"))
            for n in range(3):
                await session.venue.submit(limit(BOB, f"buy-{n}", Side.BUY, "100.5", "1"))
            first = await session.http.get("/v1/updates", params={"wait_seconds": 5})
            seen = first.json()["updates"]
            cursor = tape_submits(tmp_path / "tape")["buy-0"]

            # Nothing was acknowledged, so another reader starts at the same update.
            async with SimulatorVenue(str(session.http.base_url)) as other:
                assert (await fills(other, 6))[0].venue_fill_id == seen[0]["fill_id"]
            await session.http.get("/v1/updates", params={"after": cursor})
            resumed = await fills(session.venue, 4)
            assert summary(resumed[0]) == ("buy-1", "100.50000000", "1")

            beyond = await session.http.get("/v1/updates", params={"after": 10**9})
            assert beyond.status_code == 409

    run(scenario)


def test_a_cursor_of_another_tape_is_refused_and_forgets_nothing(tmp_path: Path) -> None:
    async def scenario() -> None:
        tape_ids = []
        for _ in range(2):
            async with running(tmp_path / "tape") as session:
                await session.venue.submit(limit(ALICE, "buy", Side.BUY, "101"))
                batch = (await session.http.get("/v1/updates", params={"wait_seconds": 5})).json()
                tape_ids.append(batch["tape_id"])

                after = {"after": batch["cursor"]}
                other = {**after, "tape_id": batch["tape_id"] + 1}
                refused = await session.http.get("/v1/updates", params=other)
                assert refused.status_code == 409
                again = await session.http.get("/v1/updates")
                assert again.json()["updates"] == batch["updates"] != []
                same = await session.http.get(
                    "/v1/updates", params={**after, "tape_id": batch["tape_id"]}
                )
                assert same.json()["updates"] == []
        assert tape_ids[0] == tape_ids[1]

    run(scenario)


@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGKILL])
def test_a_restart_replays_the_tape_into_the_same_orders_and_fills(
    tmp_path: Path, stop: signal.Signals
) -> None:
    binance = FakeBinance(is_ticking=False)

    async def scenario() -> None:
        async with binance.running():
            config = config_for(binance, tmp_path / "tape")
            url = f"http://{config.host}:{config.port}"
            process = await start_process(config)
            try:
                async with SimulatorVenue(url) as venue, httpx.AsyncClient(base_url=url) as http:
                    session = Session(binance, venue, http)
                    await until_up(http)
                    await session.sync_books()
                    sell = limit(ALICE, "sell", Side.SELL, "100.5", "3")
                    gone = limit(ALICE, "gone", Side.SELL, "100.9")
                    expired = ioc(ALICE, "expired", Side.BUY, "50")
                    await venue.submit(sell)
                    await venue.submit(limit(BOB, "buy", Side.BUY, "100.5"))
                    await venue.submit(gone)
                    await venue.cancel(gone.ref, gone.symbol)
                    await venue.submit(expired)
                    before = await take(venue, 4)

                    # A gateway waiting for updates must not hold up the stop.
                    waiting = asyncio.create_task(take(venue, 5))
                    await asyncio.sleep(0.05)
                    process.send_signal(stop)
                    async with asyncio.timeout(5):
                        exit_code = await process.wait()
                    with pytest.raises(httpx.HTTPError):
                        await waiting
                    assert exit_code == (0 if stop == signal.SIGTERM else -signal.SIGKILL)

                    binance.streams_requested.clear()
                    process = await start_process(config)
                    await until_up(http)
                    assert await venue.has_order(sell)
                    assert Decimal((await session.state(sell.ref))["filled_quantity"]) == 1
                    assert (await session.state(gone.ref))["state"] == "CANCELED"
                    assert (await session.state(expired.ref))["state"] == "EXPIRED"
                    assert await session.balances(BOB) == {
                        "BTC": Decimal(1),
                        "USDT": Decimal("-100.5"),
                    }
                    async with SimulatorVenue(url) as new_gateway:
                        assert await take(new_gateway, 4) == before

                    await session.sync_books()
                    await venue.submit(limit(BOB, "again", Side.BUY, "100.5", "2"))
                    await take(venue, 2)
                    assert (await session.state(sell.ref))["state"] == "FILLED"
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()

    run(scenario)


@pytest.mark.parametrize(
    ("queue_model", "other", "filled"),
    [
        (None, QueueModel.PESSIMISTIC, ["0.25", "0.75"]),
        (QueueModel.PROPORTIONAL, QueueModel.PESSIMISTIC, ["0.25", "0.75"]),
        (QueueModel.PESSIMISTIC, QueueModel.PROPORTIONAL, ["0.5"]),
    ],
)
def test_a_tape_keeps_the_queue_model_it_was_started_with(
    tmp_path: Path, queue_model: QueueModel | None, other: QueueModel, filled: list[str]
) -> None:
    tape = tmp_path / "tape"
    order = SubmitCommand(ALICE, "buy", "BTCUSDT", MarketSide.BUY, 100 * 10**8, 10**8)
    sold = market_tape.trade(MarketSide.SELL, "100", "0.75")

    async def scenario() -> None:
        with Simulator.open(tape, ["BTCUSDT"], queue_model=queue_model) as simulator:
            simulator.append_market([market_tape.snapshot(market_tape.bid("100", "1"))], 0)
            await simulator.submit(order)
            # Half of the size ahead of the order is canceled.
            canceled = market_tape.update(market_tape.bid("100", "0.5"))
            simulator.append_market([canceled, sold], 0)
            await asyncio.sleep(0.01)
        with Simulator.open(tape, ["BTCUSDT"]) as simulator:
            simulator.append_market([sold], 0)
            await asyncio.sleep(0.01)
        with (
            pytest.raises(ValueError, match="was started with the"),
            Simulator.open(tape, ["BTCUSDT"], queue_model=other),
        ):
            pass
        with Simulator.open(tape, ["BTCUSDT"], queue_model=queue_model) as simulator:
            updates = (await simulator.updates_after(None, 0)).updates
            assert [f"{u.quantity.normalize():f}" for u in updates if u.kind == "fill"] == filled

    run(scenario)


def test_a_second_simulator_on_one_tape_is_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape") as session:
            with pytest.raises(RuntimeError, match="another process is writing"):
                await serve(session.config, asyncio.Event())

    run(scenario)


def test_config_reads_the_environment() -> None:
    config = SimulatorConfig.from_env(
        {
            "MERIDIAN_TAPE_DIR": "/data/tape",
            "MERIDIAN_SIMULATOR_HOST": "0.0.0.0",
            "MERIDIAN_SIMULATOR_PORT": "9000",
            "MERIDIAN_SIMULATOR_QUEUE_MODEL": "pessimistic",
        }
    )

    assert (config.host, config.port) == ("0.0.0.0", 9000)
    assert config.queue_model is QueueModel.PESSIMISTIC
    assert config.feed.symbols == ("BTCUSDT", "ETHUSDT")
    assert SimulatorConfig.from_env({"MERIDIAN_TAPE_DIR": "t"}).host == "127.0.0.1"
    assert SimulatorConfig.from_env({"MERIDIAN_TAPE_DIR": "t"}).queue_model is None
    small = SimulatorConfig.from_env(
        {"MERIDIAN_TAPE_DIR": "t", "MERIDIAN_SIMULATOR_SEGMENT_BYTES": "4096"}
    )
    assert small.segment_bytes == 4096


@pytest.mark.parametrize("size", ["", "0", "-1", "8MB"])
def test_an_invalid_segment_size_is_refused(size: str) -> None:
    with pytest.raises(ValueError, match="MERIDIAN_SIMULATOR_SEGMENT_BYTES"):
        SimulatorConfig.from_env(
            {"MERIDIAN_TAPE_DIR": "t", "MERIDIAN_SIMULATOR_SEGMENT_BYTES": size}
        )


def test_an_unknown_queue_model_is_refused() -> None:
    env = {"MERIDIAN_TAPE_DIR": "t", "MERIDIAN_SIMULATOR_QUEUE_MODEL": "optimistic"}

    with pytest.raises(ValueError, match="proportional, pessimistic, got 'optimistic'"):
        SimulatorConfig.from_env(env)


@pytest.mark.parametrize("port", ["", "0", "65536", "http"])
def test_an_invalid_port_is_refused(port: str) -> None:
    with pytest.raises(ValueError, match="MERIDIAN_SIMULATOR_PORT"):
        SimulatorConfig.from_env({"MERIDIAN_TAPE_DIR": "t", "MERIDIAN_SIMULATOR_PORT": port})
