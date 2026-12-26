"""Cash movements and FX conversions, the only entries that a User records (ADR 0007).

Both are for Simulator-routed Accounts only, which the caller must have checked.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from meridian.bus import Connection
from meridian.ledger._average_cost import PRECISION
from meridian.ledger._journal import Entry, Posting, against_funding, write_entry
from meridian.ledger._scope import set_account_scope
from meridian.ledger.books import Amount, plain

type FundingAsset = Literal["SGD", "USD", "IDR", "USDT", "BTC", "ETH"]
"""Every Asset a Simulator-routed Account can hold."""

type CashMovementKind = Literal["deposit", "withdrawal"]


class RecordRefusedError(Exception):
    """Nothing was booked. The message says why, for the User."""


class _NewRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    event_id: UUID
    """The same on every retry, and unique across Accounts."""
    created_by: str = Field(pattern=r"\S")
    """Who asked for it, such as `user:<User ID>`."""


class NewCashMovement(_NewRecord):
    kind: CashMovementKind
    asset: FundingAsset
    amount: Amount = Field(gt=0)


class NewFxConversion(_NewRecord):
    from_asset: FundingAsset
    from_amount: Amount = Field(gt=0)
    to_asset: FundingAsset
    rate: Amount = Field(gt=0)

    @model_validator(mode="after")
    def _changes_the_asset(self) -> Self:
        if self.from_asset == self.to_asset:
            raise ValueError("an FX conversion needs two different Assets")
        return self


@dataclass(frozen=True, slots=True)
class CashMovement:
    id: UUID
    kind: CashMovementKind
    asset: FundingAsset
    amount: Amount
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class FxConversion:
    id: UUID
    from_asset: FundingAsset
    from_amount: Amount
    to_asset: FundingAsset
    to_amount: Amount
    """Exact, never rounded."""
    rate: Amount
    recorded_at: datetime


def record_cash_movement(
    connection: Connection, account_id: UUID, new: NewCashMovement
) -> CashMovement:
    """Book it, or return what an earlier try with the same event ID booked."""
    received = new.amount if new.kind == "deposit" else new.amount.copy_negate()
    postings = against_funding("holding", new.asset, received)
    recorded_at = _record(connection, account_id, "cash_movement", new, postings)
    return CashMovement(new.event_id, new.kind, new.asset, new.amount, recorded_at)


def record_fx_conversion(
    connection: Connection, account_id: UUID, new: NewFxConversion
) -> FxConversion:
    """Book it, or return what an earlier try with the same event ID booked."""
    with localcontext(prec=PRECISION):
        to_amount = new.from_amount * new.rate
        postings = [
            Posting("holding", new.from_asset, -new.from_amount),
            Posting("fx_clearing", new.from_asset, new.from_amount),
            Posting("fx_clearing", new.to_asset, -to_amount),
            Posting("holding", new.to_asset, to_amount),
        ]
    recorded_at = _record(connection, account_id, "fx_conversion", new, postings)
    return FxConversion(
        id=new.event_id,
        from_asset=new.from_asset,
        from_amount=new.from_amount,
        to_asset=new.to_asset,
        to_amount=to_amount,
        rate=new.rate,
        recorded_at=recorded_at,
    )


def _record(
    connection: Connection,
    account_id: UUID,
    kind: str,
    new: _NewRecord,
    postings: Sequence[Posting],
) -> datetime:
    """Returns when it was first booked."""
    with connection.transaction():
        connection.execute("SET TRANSACTION READ WRITE")
        set_account_scope(connection, account_id)
        # One at a time per Account, so that two withdrawals cannot spend the same balance and a
        # retry waits for the try before it. Fills do not wait: the Venue has already made them.
        connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(account_id),)
        )
        recorded_at = _find_recorded(connection, account_id, kind, new.event_id, postings)
        if recorded_at is not None:
            return recorded_at
        for posting in postings:
            if posting.kind == "holding" and posting.amount < 0:
                _require_holding(connection, account_id, posting.asset, posting.amount.copy_abs())
        now = datetime.now(UTC)
        entry = Entry(account_id, new.event_id, kind, new.created_by, now)
        write_entry(connection, entry, postings)
        return now


def _find_recorded(
    connection: Connection, account_id: UUID, kind: str, event_id: UUID, postings: Sequence[Posting]
) -> datetime | None:
    rows = connection.execute(
        """
        SELECT e.kind AS entry_kind, e.occurred_at, a.kind, a.asset, p.amount
        FROM journal_entries e
        JOIN postings p ON p.entry_id = e.id
        JOIN ledger_accounts a ON a.id = p.ledger_account_id
        WHERE e.owner_account_id = %s AND e.source_event_id = %s
        """,
        (account_id, event_id),
    ).fetchall()
    if not rows:
        return None
    booked = {Posting(row["kind"], row["asset"], row["amount"]) for row in rows}
    # The Postings say everything the request did: the rate is the ratio of the two amounts.
    if rows[0]["entry_kind"] != kind or booked != set(postings):
        raise RecordRefusedError("This Idempotency key was used with a different body")
    recorded_at: datetime = rows[0]["occurred_at"]
    return recorded_at.astimezone(UTC)


def _require_holding(connection: Connection, account_id: UUID, asset: str, amount: Decimal) -> None:
    row = connection.execute(
        """
        SELECT coalesce(sum(p.amount), 0) AS holding
        FROM ledger_accounts a JOIN postings p ON p.ledger_account_id = a.id
        WHERE a.owner_account_id = %s AND a.kind = 'holding' AND a.asset = %s
        """,
        (account_id, asset),
    ).fetchone()
    holding = Decimal(0) if row is None else row["holding"]
    if holding < amount:
        raise RecordRefusedError(
            f"The Account holds {plain(holding)} {asset}, which is less than {plain(amount)}"
        )
