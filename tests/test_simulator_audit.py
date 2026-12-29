"""The audit reads what the Simulator did from the Tape, beside the running Simulator."""

import asyncio
import os
import subprocess
import sys
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from simulator_session import ALICE, BOB, fills, limit, running

from meridian.gateway.venue import Side
from meridian.marketdata import Side as MarketSide
from meridian.simulator.audit import Audit, audit
from meridian.simulator.messages import OrderState
from meridian.simulator.tape_codec import SubmitCommand, encode_order_command
from meridian.tape import TapeWriter


def test_audit_agrees_with_what_the_running_simulator_reported(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path) as session:
            await session.venue.submit(limit(ALICE, "sell", Side.SELL, "100.5", "2"))
            await session.venue.submit(limit(BOB, "buy", Side.BUY, "100.5"))
            reported = await fills(session.venue, 2)

            found = audit(tmp_path, {ALICE})

            [fill] = found.fills
            [expected] = [each for each in reported if each.ref.account_id == ALICE]
            assert (fill.fill_id, fill.price, fill.quantity, fill.filled_at) == (
                expected.venue_fill_id,
                expected.price,
                expected.quantity,
                expected.filled_at,
            )
            assert (fill.venue_client_order_id, fill.side) == ("sell", MarketSide.SELL)
            [order] = found.orders
            assert (order.venue_client_order_id, order.quantity) == ("sell", Decimal(2))
            assert order.state is OrderState.PARTIALLY_FILLED
            # Replaying beside it must leave the Simulator as it was.
            await session.venue.submit(limit(BOB, "after", Side.BUY, "100.5"))
            assert {each.venue_client_order_id for each in audit(tmp_path, {BOB}).fills} == {
                "buy",
                "after",
            }

    asyncio.run(scenario())


def test_audit_says_how_each_order_ended_or_that_it_is_open(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path) as session:
            kept, canceled = (limit(ALICE, name, Side.BUY, "1") for name in ("kept", "canceled"))
            await session.venue.submit(kept)
            await session.venue.submit(canceled)
            await session.venue.cancel(canceled.ref, canceled.symbol)

            states = {
                each.venue_client_order_id: each.state for each in audit(tmp_path, {ALICE}).orders
            }

            assert states == {"kept": OrderState.ACCEPTED, "canceled": OrderState.CANCELED}

    asyncio.run(scenario())


def test_an_order_placed_twice_shows_twice(tmp_path: Path) -> None:
    command = SubmitCommand(
        account_id=ALICE,
        venue_client_order_id="twice",
        symbol="BTCUSDT",
        side=MarketSide.BUY,
        price=1,
        quantity=1,
    )
    with TapeWriter(tmp_path) as writer:
        for timestamp_ns in (1, 2):
            writer.append(timestamp_ns, *encode_order_command(command))
        writer.append(3, *encode_order_command(replace(command, account_id=BOB)))

    found = audit(tmp_path, {ALICE})

    assert [each.venue_client_order_id for each in found.orders] == ["twice", "twice"]


@pytest.mark.parametrize("arguments", [[], ["not-an-account"]])
def test_command_refuses_unclear_arguments(arguments: list[str], tmp_path: Path) -> None:
    assert _run(tmp_path, *arguments).returncode == 2


def test_command_prints_the_audit_as_json(tmp_path: Path) -> None:
    with TapeWriter(tmp_path):
        pass

    result = _run(tmp_path, str(ALICE))

    assert Audit.model_validate_json(result.stdout) == Audit(orders=[], fills=[])


def _run(tape: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "meridian.simulator.audit", *arguments],
        env={**os.environ, "MERIDIAN_TAPE_DIR": str(tape)},
        capture_output=True,
        text=True,
    )
