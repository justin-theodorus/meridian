"""What the Simulator did for some Accounts: `python -m meridian.simulator.audit <Account ID>...`.

The answer comes from the Tape alone, which is the Simulator's record (ADR 0008), replayed in
engines of this process's own. It can run beside the live Simulator and shares nothing with it.
"""

import argparse
import os
import sys
from collections.abc import Collection, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from pydantic import AwareDatetime, BaseModel

from meridian.engine import LiveEngine, OrderCanceled, OrderExpired, OrderFilled
from meridian.environment import MissingSettingError, required_env
from meridian.marketdata import Side
from meridian.simulator.core import SimulatedOrder, from_units
from meridian.simulator.messages import Amount, OrderState
from meridian.simulator.tape_codec import SubmitCommand, decode_order_command
from meridian.tape import TapeCorruptError

_EPOCH = datetime.fromtimestamp(0, UTC)


class PlacedOrder(BaseModel):
    """One submit on the Tape. An order that was placed twice is there twice."""

    account_id: UUID
    venue_client_order_id: str
    symbol: str
    side: Side
    quantity: Amount
    state: OrderState


class VenueFill(BaseModel):
    """The live Simulator charges no fees, so there is none here."""

    account_id: UUID
    venue_client_order_id: str
    fill_id: str
    symbol: str
    side: Side
    price: Amount
    quantity: Amount
    filled_at: AwareDatetime


class Audit(BaseModel):
    orders: list[PlacedOrder]
    fills: list[VenueFill]


def audit(tape: Path, account_ids: Collection[UUID]) -> Audit:
    """Replay the Tape up to its end as it is now, and return what concerns the Accounts."""
    reader, writer = os.pipe()
    try:
        os.set_blocking(writer, False)
        engine = LiveEngine(tape, writer)
        try:
            commands = {
                offset: decode_order_command(record_type, payload)
                for offset, record_type, payload in engine.recovered_orders
            }
            orders = {
                offset: SimulatedOrder(offset, command)
                for offset, command in commands.items()
                if isinstance(command, SubmitCommand) and command.account_id in account_ids
            }
            fills = []
            for _, timestamp_ns, event in engine.take_events():
                if isinstance(event, OrderFilled) and event.order_id in orders:
                    order = orders[event.order_id]
                    orders[order.id] = replace(order, filled=order.filled + event.quantity)
                    fills.append(_fill(order.command, timestamp_ns, event))
                elif isinstance(event, OrderCanceled) and event.order_id in orders:
                    orders[event.order_id] = replace(
                        orders[event.order_id], ended_as=OrderState.CANCELED
                    )
                elif isinstance(event, OrderExpired) and event.order_id in orders:
                    orders[event.order_id] = replace(
                        orders[event.order_id], ended_as=OrderState.EXPIRED
                    )
        finally:
            engine.stop()
    finally:
        os.close(reader)
        os.close(writer)
    return Audit(orders=[_order(order) for order in orders.values()], fills=fills)


def _order(order: SimulatedOrder) -> PlacedOrder:
    command = order.command
    return PlacedOrder(
        account_id=command.account_id,
        venue_client_order_id=command.venue_client_order_id,
        symbol=command.symbol,
        side=command.side,
        quantity=from_units(command.quantity),
        state=order.state,
    )


def _fill(command: SubmitCommand, timestamp_ns: int, fill: OrderFilled) -> VenueFill:
    if fill.fee:
        raise ValueError("the live Simulator charged a fee, which this audit does not know of")
    return VenueFill(
        account_id=command.account_id,
        venue_client_order_id=command.venue_client_order_id,
        fill_id=f"{fill.fill_id.tape_offset}-{fill.fill_id.index}",
        symbol=fill.symbol,
        side=command.side,
        price=from_units(fill.price),
        quantity=from_units(fill.quantity),
        filled_at=_EPOCH + timedelta(microseconds=timestamp_ns // 1000),
    )


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m meridian.simulator.audit",
        description="Print the Accounts' orders and fills on the Tape in MERIDIAN_TAPE_DIR.",
    )
    parser.add_argument("account_ids", nargs="+", type=UUID, metavar="Account ID")
    options = parser.parse_args(arguments)
    try:
        found = audit(Path(required_env("MERIDIAN_TAPE_DIR")), frozenset(options.account_ids))
    except (MissingSettingError, OSError, TapeCorruptError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    print(found.model_dump_json())
    return 0


if __name__ == "__main__":
    sys.exit(main())
