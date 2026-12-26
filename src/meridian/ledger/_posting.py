"""Posting rules: how a bus event becomes a Journal entry (ADR 0005).

An amount is positive when the Asset moves into the Ledger account. So a holding account shows what
the Account has and a fee account what it has paid, while a gain is negative in realized_pnl: it is
the source of that much of the Asset.

A Trading clearing account ends up holding minus the open position in a coin and, in the Quote
asset, what the open positions cost. Realized P&L is taken out of it, which leaves it at zero once
everything is sold.
"""

from datetime import datetime
from decimal import Decimal, localcontext
from uuid import UUID

import psycopg

from meridian.bus import (
    BusEvent,
    Connection,
    FillEvent,
    InvalidEventError,
    VenueGrantEvent,
    VenueResetEvent,
)
from meridian.ledger._average_cost import PRECISION, Holding, trade
from meridian.ledger._journal import Entry, Posting, against_funding, write_entry
from meridian.ledger._reconciliation_periods import start_period
from meridian.ledger._scope import set_account_scope

CONSUMER_NAME = "ledger"
"""Names the Ledger on the bus, and as the creator of the entries it books."""

VENUE_FILL_KEY = "journal_entries_venue_venue_fill_id_key"
"""The constraint that a Venue's fill is booked once."""

ASSETS = {"BTCUSDT": ("BTC", "USDT"), "ETHUSDT": ("ETH", "USDT")}
"""The coin and the Quote asset of each symbol."""


def book_event(connection: Connection, event: BusEvent) -> None:
    """Book the event's effects in the caller's transaction, which must not have booked it yet.

    Raises `InvalidEventError` for one that can never be booked; the caller must then roll back.
    """
    set_account_scope(connection, event.account_id)
    match event:
        case FillEvent():
            _book_fill(connection, event)
        case VenueGrantEvent():
            _book_venue_grant(connection, event)
        case VenueResetEvent():
            _book_venue_reset(connection, event)
        case _:
            raise InvalidEventError(f"the Ledger does not book {event.event_type} events")


def _entry(
    event: BusEvent, kind: str, venue: str, occurred_at: datetime, venue_fill_id: str | None = None
) -> Entry:
    return Entry(
        account_id=event.account_id,
        source_event_id=event.event_id,
        kind=kind,
        created_by=CONSUMER_NAME,
        occurred_at=occurred_at,
        venue=venue,
        venue_fill_id=venue_fill_id,
    )


def _book_fill(connection: Connection, fill: FillEvent) -> None:
    if fill.quantity <= 0 or fill.price <= 0:
        raise InvalidEventError(f"fill {fill.event_id} has no positive quantity and price")
    bought = fill.quantity if fill.side == "BUY" else -fill.quantity
    realized_pnl = _update_position(connection, fill, bought)
    postings = _fill_postings(fill, bought, realized_pnl)
    entry = _entry(fill, "fill", fill.venue, fill.filled_at, fill.venue_fill_id)
    try:
        write_entry(connection, entry, postings)
    except psycopg.errors.UniqueViolation as error:
        if error.diag.constraint_name != VENUE_FILL_KEY:
            raise
        raise InvalidEventError(
            f"fill {fill.event_id} is already booked from another event"
        ) from error


def _book_venue_grant(connection: Connection, grant: VenueGrantEvent) -> None:
    postings = _grant_postings(grant)
    if postings:
        entry = _entry(grant, "venue_grant", grant.venue, grant.granted_at)
        write_entry(connection, entry, postings)
    start_period(connection, grant.account_id, grant.granted_at)


def _book_venue_reset(connection: Connection, reset: VenueResetEvent) -> None:
    """Fees and realized P&L stay, because a reset does not undo what was paid and earned."""
    postings = [*_closing_postings(connection, reset.account_id), *_grant_postings(reset)]
    connection.execute(
        """
        UPDATE positions SET quantity = 0, cost = 0, updated_at = now() WHERE owner_account_id = %s
        """,
        (reset.account_id,),
    )
    if postings:
        entry = _entry(reset, "venue_reset", reset.venue, reset.granted_at)
        write_entry(connection, entry, postings)
    start_period(connection, reset.account_id, reset.granted_at)


def _grant_postings(grant: VenueGrantEvent | VenueResetEvent) -> list[Posting]:
    return [
        posting
        for asset, amount in grant.balances.items()
        if amount
        for posting in against_funding("holding", asset, amount)
    ]


def _closing_postings(connection: Connection, account_id: UUID) -> list[Posting]:
    """Empties the holdings, and the Trading clearing accounts along with the positions."""
    rows = connection.execute(
        """
        SELECT a.kind, a.asset, sum(p.amount) AS balance
        FROM ledger_accounts a JOIN postings p ON p.ledger_account_id = a.id
        WHERE a.owner_account_id = %s AND a.kind IN ('holding', 'trading_clearing')
        GROUP BY a.kind, a.asset HAVING sum(p.amount) <> 0 ORDER BY a.kind, a.asset
        """,
        (account_id,),
    ).fetchall()
    return [
        posting
        for row in rows
        for posting in against_funding(row["kind"], row["asset"], row["balance"].copy_negate())
    ]


def _fill_postings(fill: FillEvent, bought: Decimal, realized_pnl: Decimal) -> list[Posting]:
    coin, quote = ASSETS[fill.symbol]
    with localcontext(prec=PRECISION):
        paid = bought * fill.price
        postings = [
            Posting("holding", coin, bought),
            Posting("trading_clearing", coin, -bought),
            Posting("holding", quote, -paid),
            Posting("trading_clearing", quote, paid),
            Posting("trading_clearing", quote, realized_pnl),
            Posting("realized_pnl", quote, -realized_pnl),
            Posting("holding", fill.fee_asset, -fill.fee),
            Posting("fee", fill.fee_asset, fill.fee),
        ]
    return [posting for posting in postings if posting.amount]


def _update_position(connection: Connection, fill: FillEvent, bought: Decimal) -> Decimal:
    """Returns the realized P&L."""
    key = (fill.account_id, fill.symbol)
    connection.execute(
        """
        INSERT INTO positions (owner_account_id, symbol, quantity, cost) VALUES (%s, %s, 0, 0)
        ON CONFLICT DO NOTHING
        """,
        key,
    )
    row = connection.execute(
        """
        SELECT quantity, cost FROM positions WHERE owner_account_id = %s AND symbol = %s FOR UPDATE
        """,
        key,
    ).fetchone()
    if row is None:
        raise RuntimeError(f"the position in {fill.symbol} was not found")
    after, realized_pnl = trade(Holding(row["quantity"], row["cost"]), bought, fill.price)
    connection.execute(
        """
        UPDATE positions SET quantity = %s, cost = %s, updated_at = now()
        WHERE owner_account_id = %s AND symbol = %s
        """,
        (after.quantity, after.cost, *key),
    )
    return realized_pnl
