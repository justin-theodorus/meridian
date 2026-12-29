"""The checks that end every run: the Ledger against the Venue, and every Order placed once."""

from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from decimal import Decimal, localcontext
from uuid import UUID

from meridian.chaos._bots import Submit
from meridian.chaos._records import (
    BookedFill,
    FillRecord,
    GatewayRecords,
    LedgerRecords,
    OrderRecord,
    PositionRecord,
    of_account,
)
from meridian.chaos._results import FaultResult
from meridian.ledger import Reconciliation
from meridian.simulator.audit import Audit, PlacedOrder, VenueFill

_QUOTE_ASSET = "USDT"
_PRECISION = 100
"""Enough to add up exact amounts without rounding."""


def simulator_differences(
    account_id: UUID, gateway: GatewayRecords, ledger: LedgerRecords, venue: Audit
) -> list[str]:
    """Compare an Account's books with what the Simulator's Tape says, fill by fill and in total.

    The gateway's Reconciliation does this for Accounts on the testnet, and refuses these.
    """
    fills = [fill for fill in venue.fills if fill.account_id == account_id]
    booked = of_account(ledger.fills, account_id)
    traded = {each.asset: each.amount for each in of_account(ledger.traded, account_id)}
    filled = _total([_changes(fill) for fill in fills])
    # The Venue client order ID is the Order's ID.
    filled_orders: defaultdict[str, Decimal] = defaultdict(Decimal)
    for fill in fills:
        filled_orders[fill.venue_client_order_id] += fill.quantity
    return [
        *_fill_differences(fills, booked),
        *(
            f"{asset}: the Venue's fills add up to {theirs}, the Ledger holds {ours}"
            for asset, theirs, ours in _unequal(filled, traded)
        ),
        *(
            f"{symbol}: the gateway has a position of {theirs}, the Ledger of {ours}"
            for symbol, theirs, ours in _unequal(
                _positions(of_account(gateway.positions, account_id)),
                _positions(of_account(ledger.positions, account_id)),
            )
        ),
        *(
            f"Order {each.id} is filled at the Venue with {theirs}, at the gateway with {ours}"
            for each in of_account(gateway.orders, account_id)
            if (theirs := filled_orders[str(each.id)]) != (ours := each.filled_quantity)
        ),
        *_order_differences(
            [order for order in venue.orders if order.account_id == account_id],
            of_account(gateway.orders, account_id),
        ),
    ]


def reconciliation_differences(report: Reconciliation) -> list[str]:
    """What the gateway's Reconciliation of an Account on the testnet found."""
    found = report.differences
    return [
        *(
            f"{each.asset}: the Venue holds {each.venue}, the Ledger {each.ledger}"
            for each in found.balances
        ),
        *(
            f"Fill {each.venue_fill_id}: the Venue has {_amounts(each.venue)}, "
            f"the Ledger {_amounts(each.ledger)}"
            for each in found.fills
        ),
        *(
            f"{each.symbol}: the gateway has a position of {each.gateway}, "
            f"the Ledger of {each.ledger}"
            for each in found.positions
        ),
    ]


def duplicate_fills(
    gateway: GatewayRecords, ledger: LedgerRecords, venue: Audit | None
) -> list[str]:
    """Every fill that should not exist because its Order was placed or booked before.

    `venue` is the Simulator's record. The testnet names its own order in each Venue fill ID, so
    an Order that was placed there twice shows in the gateway's fills.
    """
    booked = Counter(fill.venue_fill_id for fill in ledger.fills)
    placements: defaultdict[UUID, set[str]] = defaultdict(set)
    filled: defaultdict[UUID, Decimal] = defaultdict(Decimal)
    for fill in gateway.fills:
        filled[fill.order_id] += fill.quantity
        if fill.venue == "binance_testnet":
            placements[fill.order_id].add(fill.venue_fill_id.rpartition("-")[0])
    submits = Counter(
        (order.account_id, order.venue_client_order_id) for order in (venue.orders if venue else [])
    )
    return [
        *(f"Fill {name} is booked {count} times" for name, count in booked.items() if count > 1),
        *(
            f"Order {order_id} filled as {len(names)} orders of the testnet"
            for order_id, names in placements.items()
            if len(names) > 1
        ),
        *(
            f"Order {name} is on the Simulator's Tape {count} times"
            for (_, name), count in submits.items()
            if count > 1
        ),
        *(
            f"Order {order.id} over {order.quantity} filled with {filled[order.id]}"
            for order in gateway.orders
            if filled[order.id] > order.quantity
        ),
    ]


def order_problems(
    orders: Sequence[OrderRecord], submits: Collection[Submit], started_at: datetime
) -> list[str]:
    """Whether each submit became one Order, and each Order has ended."""
    by_key = {(order.account_id, order.idempotency_key): order for order in orders}
    sent = {(submit.account_id, submit.idempotency_key) for submit in submits}
    lost = [
        submit
        for submit in submits
        if submit.order_id is not None
        and (
            (order := by_key.get((submit.account_id, submit.idempotency_key))) is None
            or order.id != submit.order_id
        )
    ]
    return [
        *(f"Order {submit.order_id} was confirmed to its Bot and is gone" for submit in lost),
        *(
            f"Order {order.id} was submitted by something other than this run's Bots"
            for key, order in by_key.items()
            if order.created_at >= started_at and key not in sent
        ),
        *(f"Order {order.id} is still {order.status}" for order in orders if not order.is_final),
    ]


def under_way(
    orders: Sequence[OrderRecord],
    fills: Sequence[FillRecord],
    booked: Sequence[BookedFill],
    moment: datetime,
) -> set[UUID]:
    """The Orders that were being worked on: not acknowledged yet, or with a fill not booked."""
    booked_at = {fill.venue_fill_id: fill.booked_at for fill in booked}
    with_unbooked_fill = {
        fill.order_id
        for fill in fills
        if fill.filled_at <= moment
        and (fill.venue_fill_id not in booked_at or booked_at[fill.venue_fill_id] > moment)
    }
    return {
        order.id
        for order in orders
        if order.created_at <= moment
        and (
            order.acknowledged_at is None
            or order.acknowledged_at > moment
            or order.id in with_unbooked_fill
        )
    }


def seconds_to_recover(
    orders: Sequence[OrderRecord],
    fills: Sequence[FillRecord],
    booked: Sequence[BookedFill],
    venues: Collection[str],
    repaired_at: datetime,
    round_ended_at: datetime,
) -> dict[str, float | None]:
    """For each Venue, until the first fill of an Order submitted there after the repair was booked.

    None if none was before the round ended. One Venue trades on while another is down, so they are
    never taken together.
    """
    new = {order.id for order in orders if order.created_at >= repaired_at}
    venue_of = {fill.venue_fill_id: fill.venue for fill in fills if fill.order_id in new}
    first: dict[str, datetime] = {}
    for fill in booked:
        venue = venue_of.get(fill.venue_fill_id)
        if venue is not None and fill.booked_at <= round_ended_at:
            first[venue] = min(first.get(venue, fill.booked_at), fill.booked_at)
    return {
        venue: (first[venue] - repaired_at).total_seconds() if venue in first else None
        for venue in sorted(venues)
    }


def fault_problems(faults: Sequence[FaultResult]) -> list[str]:
    """Whether the faults tested anything, and trading went on after each of them.

    A stack that refuses or rejects every Order from then on has no differences either.
    """
    if not faults:
        return ["no fault struck"]
    return [
        *(
            []
            if any(fault.orders_under_way for fault in faults)
            else ["no fault struck while an Order was under way, so the run shows nothing"]
        ),
        *(
            f"{venue} did not recover: no Order submitted there after the repair was filled and "
            f"booked before the round ended: {fault.what}"
            for fault in faults
            for venue in fault.unrecovered_venues
        ),
    ]


def _order_differences(placed: Sequence[PlacedOrder], orders: Sequence[OrderRecord]) -> list[str]:
    """Orders the Simulator has in another state, such as one still open after its cancel.

    One that only the gateway has never reached the Simulator, which is fine unless it filled.
    """
    ours = {str(order.id): order.status for order in orders}
    return [
        f"Order {name} is {order.state} at the Venue and {ours.get(name, 'unknown')} at the gateway"
        for order in placed
        if (name := order.venue_client_order_id) not in ours or ours[name] != order.state
    ]


def _fill_differences(fills: Sequence[VenueFill], booked: Sequence[BookedFill]) -> list[str]:
    theirs = {fill.fill_id: _changes(fill) for fill in fills}
    ours = {fill.venue_fill_id: fill.changes for fill in booked}
    return [
        f"Fill {name}: the Venue has {_amounts(theirs.get(name))}, "
        f"the Ledger {_amounts(ours.get(name))}"
        for name in sorted(theirs.keys() | ours.keys())
        if theirs.get(name) != ours.get(name)
    ]


def _changes(fill: VenueFill) -> dict[str, Decimal]:
    with localcontext(prec=_PRECISION):
        bought = fill.quantity if fill.side == "BUY" else -fill.quantity
        return {
            fill.symbol.removesuffix(_QUOTE_ASSET): bought,
            _QUOTE_ASSET: -bought * fill.price,
        }


def _total(changes: Sequence[Mapping[str, Decimal]]) -> dict[str, Decimal]:
    totals: defaultdict[str, Decimal] = defaultdict(Decimal)
    with localcontext(prec=_PRECISION):
        for change in changes:
            for asset, amount in change.items():
                totals[asset] += amount
    return dict(totals)


def _positions(records: Sequence[PositionRecord]) -> dict[str, Decimal]:
    return {record.symbol: record.quantity for record in records}


def _unequal(
    theirs: Mapping[str, Decimal], ours: Mapping[str, Decimal]
) -> list[tuple[str, Decimal, Decimal]]:
    """Every name whose two amounts differ. One that is missing counts as zero."""
    zero = Decimal(0)
    return [
        (name, theirs.get(name, zero), ours.get(name, zero))
        for name in sorted(theirs.keys() | ours.keys())
        if theirs.get(name, zero) != ours.get(name, zero)
    ]


def _amounts(changes: Mapping[str, Decimal] | None) -> str:
    if changes is None:
        return "nothing"
    return ", ".join(f"{amount:f} {asset}" for asset, amount in sorted(changes.items()))
