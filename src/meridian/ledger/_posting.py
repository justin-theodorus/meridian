"""Posting rules: how a bus event becomes a Journal entry (ADR 0005).

An amount is positive when the Asset moves into the Ledger account. So a holding account shows what
the Account has and a fee account what it has paid, while a gain is negative in realized_pnl: it is
the source of that much of the Asset.

A Trading clearing account ends up holding minus the open position in a coin and, in the Quote
asset, what the open positions cost. Realized P&L is taken out of it, which leaves it at zero once
everything is sold.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from uuid import UUID

from meridian.bus import BusEvent, Connection, FillEvent, VenueGrantEvent, VenueResetEvent
from meridian.ledger._average_cost import PRECISION, Holding, trade
from meridian.ledger._reconciliation_periods import start_period
from meridian.ledger._scope import set_account_scope

CONSUMER_NAME = "ledger"
"""Names the Ledger on the bus, and as the creator of the entries it books."""

ASSETS = {"BTCUSDT": ("BTC", "USDT"), "ETHUSDT": ("ETH", "USDT")}
"""The coin and the Quote asset of each symbol."""


@dataclass(frozen=True, slots=True)
class _Posting:
    kind: str
    asset: str
    amount: Decimal


@dataclass(frozen=True, slots=True)
class _Entry:
    kind: str
    venue: str
    venue_fill_id: str | None
    occurred_at: datetime


def book_event(connection: Connection, event: BusEvent) -> None:
    """Book the event's effects in the caller's transaction, which must not have booked it yet."""
    set_account_scope(connection, event.account_id)
    match event:
        case FillEvent():
            _book_fill(connection, event)
        case VenueGrantEvent():
            _book_venue_grant(connection, event)
        case VenueResetEvent():
            _book_venue_reset(connection, event)
        case _:
            raise TypeError(f"the Ledger does not book {event.event_type} events")


def _book_fill(connection: Connection, fill: FillEvent) -> None:
    if fill.quantity <= 0 or fill.price <= 0:
        raise ValueError(f"fill {fill.event_id} has no positive quantity and price")
    bought = fill.quantity if fill.side == "BUY" else -fill.quantity
    realized_pnl = _update_position(connection, fill, bought)
    postings = _fill_postings(fill, bought, realized_pnl)
    entry = _Entry("fill", fill.venue, fill.venue_fill_id, fill.filled_at)
    _write_entry(connection, fill, entry, postings)


def _book_venue_grant(connection: Connection, grant: VenueGrantEvent) -> None:
    postings = _grant_postings(grant)
    if postings:
        entry = _Entry("venue_grant", grant.venue, None, grant.granted_at)
        _write_entry(connection, grant, entry, postings)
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
        entry = _Entry("venue_reset", reset.venue, None, reset.granted_at)
        _write_entry(connection, reset, entry, postings)
    start_period(connection, reset.account_id, reset.granted_at)


def _grant_postings(grant: VenueGrantEvent | VenueResetEvent) -> list[_Posting]:
    return [
        posting
        for asset, amount in grant.balances.items()
        if amount
        for posting in _against_funding("holding", asset, amount)
    ]


def _closing_postings(connection: Connection, account_id: UUID) -> list[_Posting]:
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
        for posting in _against_funding(row["kind"], row["asset"], row["balance"].copy_negate())
    ]


def _against_funding(kind: str, asset: str, amount: Decimal) -> tuple[_Posting, _Posting]:
    # Not -amount, which rounds to 28 digits.
    return _Posting(kind, asset, amount), _Posting("funding", asset, amount.copy_negate())


def _fill_postings(fill: FillEvent, bought: Decimal, realized_pnl: Decimal) -> list[_Posting]:
    coin, quote = ASSETS[fill.symbol]
    with localcontext(prec=PRECISION):
        paid = bought * fill.price
        postings = [
            _Posting("holding", coin, bought),
            _Posting("trading_clearing", coin, -bought),
            _Posting("holding", quote, -paid),
            _Posting("trading_clearing", quote, paid),
            _Posting("trading_clearing", quote, realized_pnl),
            _Posting("realized_pnl", quote, -realized_pnl),
            _Posting("holding", fill.fee_asset, -fill.fee),
            _Posting("fee", fill.fee_asset, fill.fee),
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


def _write_entry(
    connection: Connection, event: BusEvent, entry: _Entry, postings: list[_Posting]
) -> None:
    row = connection.execute(
        """
        INSERT INTO journal_entries (owner_account_id, source_event_id, kind, venue, venue_fill_id,
                                     created_by, occurred_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id
        """,
        (
            event.account_id,
            event.event_id,
            entry.kind,
            entry.venue,
            entry.venue_fill_id,
            CONSUMER_NAME,
            entry.occurred_at,
        ),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"the Journal entry for {event.event_id} was not written")
    with connection.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO ledger_accounts (owner_account_id, kind, asset) VALUES (%s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            sorted({(event.account_id, posting.kind, posting.asset) for posting in postings}),
        )
        cursor.executemany(
            """
            INSERT INTO postings (entry_id, ledger_account_id, owner_account_id, asset, amount)
            SELECT %s, id, owner_account_id, asset, %s FROM ledger_accounts
            WHERE owner_account_id = %s AND kind = %s AND asset = %s
            """,
            [
                (row["id"], posting.amount, event.account_id, posting.kind, posting.asset)
                for posting in postings
            ],
        )
