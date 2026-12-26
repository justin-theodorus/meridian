"""Reconciliation: comparing an Account's books with the Venue's records and the gateway's position.

It covers the current Reconciliation period only (ADR 0007) and never compares P&L.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Literal
from uuid import UUID

from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from meridian.bus import Connection
from meridian.bus.events import Side, Symbol
from meridian.ledger._average_cost import PRECISION
from meridian.ledger._posting import ASSETS
from meridian.ledger._scope import set_account_scope
from meridian.ledger.books import Amount, read_balances, read_positions

type Source = Literal["venue_api", "csv"]


class PeriodNotBookedError(Exception):
    """The Ledger has not yet booked the Venue grant that the Venue's records follow."""


class _Input(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class VenueFill(_Input):
    venue_fill_id: str
    symbol: Symbol
    side: Side
    price: Amount = Field(gt=0)
    quantity: Amount = Field(gt=0)
    fee: Amount
    fee_asset: str
    filled_at: AwareDatetime


class VenueRecords(_Input):
    """What a Venue says that an Account holds and has traded."""

    balances: dict[str, Amount]
    """Amount per Asset, including what open Orders lock."""
    fills: list[VenueFill]
    """Each with its own Venue fill ID. Some may be older than the Reconciliation period."""


class NewReconciliation(_Input):
    source: Source
    period_started_at: AwareDatetime
    """When the latest Venue grant that the gateway knows of was given."""
    venue: VenueRecords
    gateway_positions: dict[str, Amount]
    """The position in each symbol's Exposure."""
    keeps_differences: bool
    """Whether to save a report that has differences. They may be fills still on their way."""


@dataclass(frozen=True, slots=True)
class BalanceDifference:
    asset: str
    venue: Amount
    ledger: Amount


@dataclass(frozen=True, slots=True)
class FillDifference:
    """A fill that only one side has, or that moved other amounts at each."""

    venue_fill_id: str
    filled_at: datetime
    venue: dict[str, Amount] | None
    """What the fill and its fee added to each Asset. None if the Venue has no such fill."""
    ledger: dict[str, Amount] | None
    """The same as booked. None if the Ledger has no such fill."""


@dataclass(frozen=True, slots=True)
class PositionDifference:
    symbol: str
    gateway: Amount
    ledger: Amount


@dataclass(frozen=True, slots=True)
class Differences:
    balances: list[BalanceDifference]
    fills: list[FillDifference]
    positions: list[PositionDifference]

    @property
    def is_empty(self) -> bool:
        return not (self.balances or self.fills or self.positions)


@dataclass(frozen=True, slots=True)
class Reconciliation:
    """The report of one Reconciliation. It never changes."""

    id: UUID
    source: Source
    period_started_at: datetime
    created_at: datetime
    is_clean: bool
    """Whether there are no differences at all."""
    matched_fills: int
    earlier_fills: int
    """Fills of the Venue left out because the period's Venue grant already includes them."""
    differences: Differences


@dataclass(frozen=True, slots=True)
class _Period:
    id: int
    started_at: datetime
    follows_entry_id: int


@dataclass(frozen=True, slots=True)
class _BookedFill:
    filled_at: datetime
    changes: dict[str, Decimal]
    is_in_period: bool


@dataclass(frozen=True, slots=True)
class _ComparedFills:
    matched: int
    earlier: int
    differences: list[FillDifference]


_DIFFERENCES = TypeAdapter(Differences)


def reconcile(
    connection: Connection, account_id: UUID, new: NewReconciliation
) -> Reconciliation | None:
    """Compare and save the report. None means there are differences, which were not to be kept."""
    with connection.transaction():
        # One snapshot, so that a fill booked meanwhile is in all that is read or in none of it.
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ WRITE")
        set_account_scope(connection, account_id)
        period = _current_period(connection, account_id)
        if period is None or period.started_at != new.period_started_at:
            raise PeriodNotBookedError
        holdings = {each.asset: each.holding for each in read_balances(connection, account_id)}
        positions = {each.symbol: each.quantity for each in read_positions(connection, account_id)}
        fills = _compare_fills(
            new.venue.fills, _booked_fills(connection, account_id, period, new.venue.fills), period
        )
        differences = Differences(
            balances=[
                BalanceDifference(asset, venue, ledger)
                for asset, venue, ledger in _unequal(new.venue.balances, holdings)
            ],
            fills=fills.differences,
            positions=[
                PositionDifference(symbol, gateway, ledger)
                for symbol, gateway, ledger in _unequal(new.gateway_positions, positions)
            ],
        )
        if not differences.is_empty and not new.keeps_differences:
            return None
        return _save(connection, account_id, period, new.source, fills, differences)


def read_reconciliation(
    connection: Connection, account_id: UUID, reconciliation_id: UUID
) -> Reconciliation | None:
    with connection.transaction():
        set_account_scope(connection, account_id)
        row = connection.execute(
            """
            SELECT r.id, r.source, p.started_at AS period_started_at, r.created_at,
                   r.matched_fills, r.earlier_fills, r.differences
            FROM reconciliations r JOIN reconciliation_periods p ON p.id = r.period_id
            WHERE r.id = %s AND r.owner_account_id = %s
            """,
            (reconciliation_id, account_id),
        ).fetchone()
    if row is None:
        return None
    differences = _DIFFERENCES.validate_python(row["differences"])
    return Reconciliation(
        **{**row, "differences": differences},
        is_clean=differences.is_empty,
    )


def _current_period(connection: Connection, account_id: UUID) -> _Period | None:
    row = connection.execute(
        """
        SELECT id, started_at, coalesce(follows_entry_id, 0) AS follows_entry_id
        FROM reconciliation_periods WHERE owner_account_id = %s AND ended_at IS NULL
        """,
        (account_id,),
    ).fetchone()
    return None if row is None else _Period(**row)


def _booked_fills(
    connection: Connection, account_id: UUID, period: _Period, venue_fills: list[VenueFill]
) -> dict[str, _BookedFill]:
    """The period's fills, and those of earlier periods that the Venue still lists."""
    rows = connection.execute(
        """
        SELECT e.venue_fill_id, e.occurred_at, e.id > %(follows)s AS is_in_period, p.asset,
               sum(p.amount) AS change
        FROM journal_entries e
        JOIN postings p ON p.entry_id = e.id
        JOIN ledger_accounts a ON a.id = p.ledger_account_id AND a.kind = 'holding'
        WHERE e.owner_account_id = %(account)s AND e.kind = 'fill'
          AND (e.id > %(follows)s OR e.venue_fill_id = ANY(%(listed)s))
        GROUP BY e.id, p.asset ORDER BY e.id, p.asset
        """,
        {
            "account": account_id,
            "follows": period.follows_entry_id,
            "listed": [fill.venue_fill_id for fill in venue_fills],
        },
    ).fetchall()
    fills: dict[str, _BookedFill] = {}
    for row in rows:
        fill = fills.setdefault(
            row["venue_fill_id"], _BookedFill(row["occurred_at"], {}, row["is_in_period"])
        )
        if row["change"]:
            fill.changes[row["asset"]] = row["change"]
    return fills


def _compare_fills(
    venue_fills: list[VenueFill], booked: Mapping[str, _BookedFill], period: _Period
) -> _ComparedFills:
    matched = earlier = 0
    differences: list[FillDifference] = []
    for fill in venue_fills:
        changes = _changes(fill)
        entry = booked.get(fill.venue_fill_id)
        in_period = entry if entry is not None and entry.is_in_period else None
        if in_period is not None and in_period.changes == changes:
            matched += 1
        elif in_period is None and _is_earlier(fill, changes, entry, period):
            earlier += 1
        else:
            differences.append(
                FillDifference(
                    fill.venue_fill_id,
                    fill.filled_at,
                    venue=changes,
                    ledger=None if in_period is None else in_period.changes,
                )
            )
    listed = {fill.venue_fill_id for fill in venue_fills}
    differences += [
        FillDifference(venue_fill_id, entry.filled_at, venue=None, ledger=entry.changes)
        for venue_fill_id, entry in booked.items()
        if entry.is_in_period and venue_fill_id not in listed
    ]
    return _ComparedFills(matched, earlier, sorted(differences, key=lambda each: each.filled_at))


def _is_earlier(
    fill: VenueFill, changes: dict[str, Decimal], entry: _BookedFill | None, period: _Period
) -> bool:
    """Whether the period's Venue grant includes the fill, which is not booked in the period.

    Where it was booked says so for certain. The Venue's time has to do for one never booked, such
    as a trade from before the Account was created. If the clocks differ, the balances still show
    a fill that was wrongly left out.
    """
    was_booked_before = entry is not None and entry.changes == changes
    return was_booked_before or fill.filled_at <= period.started_at


def _changes(fill: VenueFill) -> dict[str, Decimal]:
    """What the fill and its fee add to each Asset."""
    coin, quote = ASSETS[fill.symbol]
    changes: dict[str, Decimal] = {}
    with localcontext(prec=PRECISION):
        bought = fill.quantity if fill.side == "BUY" else -fill.quantity
        for asset, amount in (
            (coin, bought),
            (quote, -bought * fill.price),
            (fill.fee_asset, -fill.fee),
        ):
            changes[asset] = changes.get(asset, Decimal(0)) + amount
    return {asset: amount for asset, amount in sorted(changes.items()) if amount}


def _unequal(
    theirs: Mapping[str, Decimal], booked: Mapping[str, Decimal]
) -> list[tuple[str, Decimal, Decimal]]:
    """Every name whose two amounts differ. One that is missing counts as zero."""
    zero = Decimal(0)
    return [
        (name, theirs.get(name, zero), booked.get(name, zero))
        for name in sorted(theirs.keys() | booked.keys())
        if theirs.get(name, zero) != booked.get(name, zero)
    ]


def _save(
    connection: Connection,
    account_id: UUID,
    period: _Period,
    source: Source,
    fills: _ComparedFills,
    differences: Differences,
) -> Reconciliation:
    row = connection.execute(
        """
        INSERT INTO reconciliations (owner_account_id, period_id, source, matched_fills,
                                     earlier_fills, differences)
        VALUES (%s, %s, %s, %s, %s, %s) RETURNING id, created_at
        """,
        (
            account_id,
            period.id,
            source,
            fills.matched,
            fills.earlier,
            Jsonb(_DIFFERENCES.dump_python(differences, mode="json")),
        ),
    ).fetchone()
    if row is None:
        raise RuntimeError("the Reconciliation was not saved")
    return Reconciliation(
        id=row["id"],
        source=source,
        period_started_at=period.started_at,
        created_at=row["created_at"],
        is_clean=differences.is_empty,
        matched_fills=fills.matched,
        earlier_fills=fills.earlier,
        differences=differences,
    )
