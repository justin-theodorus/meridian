"""What the gateway, the Ledger and the Venue each say happened to the Accounts of a run.

The databases are read as their owners, whom row-level security does not hide any Account from.
"""

from collections.abc import Collection, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict

from meridian.chaos._stack import Stack
from meridian.simulator.audit import Audit

_AUDIT_TIMEOUT_SECONDS = 1800
"""It replays the whole Tape, which on a stack that has run for days is long."""
FINAL_STATUSES = frozenset({"FILLED", "CANCELED", "EXPIRED", "REJECTED"})

# Amounts go as text, because a JSON number may pass through a binary float.
_GATEWAY_SQL = """
SELECT json_build_object(
  'unpublished', (SELECT count(*) FROM outbox
                  WHERE published_at IS NULL AND account_id = ANY(:'accounts'::uuid[])),
  'orders', (SELECT coalesce(json_agg(json_build_object(
      'id', id, 'account_id', account_id, 'idempotency_key', idempotency_key, 'status', status,
      'quantity', quantity::text, 'filled_quantity', filled_quantity::text,
      'created_at', created_at, 'acknowledged_at', acknowledged_at) ORDER BY created_at, id), '[]')
    FROM orders WHERE account_id = ANY(:'accounts'::uuid[])),
  'fills', (SELECT coalesce(json_agg(json_build_object(
      'account_id', account_id, 'order_id', order_id, 'venue', venue,
      'venue_fill_id', venue_fill_id, 'quantity', quantity::text, 'filled_at', filled_at)
      ORDER BY recorded_at, id), '[]')
    FROM fills WHERE account_id = ANY(:'accounts'::uuid[])),
  'positions', (SELECT coalesce(json_agg(json_build_object(
      'account_id', account_id, 'symbol', symbol, 'quantity', position_qty::text)), '[]')
    FROM exposures WHERE account_id = ANY(:'accounts'::uuid[])))
"""

_LEDGER_SQL = """
SELECT json_build_object(
  'fills', (SELECT coalesce(json_agg(json_build_object(
      'account_id', e.owner_account_id, 'venue_fill_id', e.venue_fill_id,
      'booked_at', e.created_at, 'changes', (
        SELECT coalesce(json_object_agg(asset, change), '{}') FROM (
          SELECT p.asset, sum(p.amount)::text AS change
          FROM postings p JOIN ledger_accounts a ON a.id = p.ledger_account_id
          WHERE p.entry_id = e.id AND a.kind = 'holding'
          GROUP BY p.asset HAVING sum(p.amount) <> 0) changed)) ORDER BY e.id), '[]')
    FROM journal_entries e
    WHERE e.kind = 'fill' AND e.owner_account_id = ANY(:'accounts'::uuid[])),
  'traded', (SELECT coalesce(json_agg(json_build_object(
      'account_id', owner_account_id, 'asset', asset, 'amount', amount)), '[]') FROM (
        SELECT p.owner_account_id, p.asset, sum(p.amount)::text AS amount
        FROM postings p JOIN ledger_accounts a ON a.id = p.ledger_account_id
        JOIN journal_entries e ON e.id = p.entry_id
        WHERE a.kind = 'holding' AND e.kind NOT IN ('cash_movement', 'fx_conversion')
          AND p.owner_account_id = ANY(:'accounts'::uuid[])
        GROUP BY p.owner_account_id, p.asset) held),
  'positions', (SELECT coalesce(json_agg(json_build_object(
      'account_id', owner_account_id, 'symbol', symbol, 'quantity', quantity::text)), '[]')
    FROM positions WHERE owner_account_id = ANY(:'accounts'::uuid[])))
"""


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True)


class OrderRecord(_Record):
    """An Order as the gateway has it."""

    id: UUID
    account_id: UUID
    idempotency_key: str
    status: str
    quantity: Decimal
    filled_quantity: Decimal
    created_at: AwareDatetime
    acknowledged_at: AwareDatetime | None

    @property
    def is_final(self) -> bool:
        return self.status in FINAL_STATUSES


class FillRecord(_Record):
    account_id: UUID
    order_id: UUID
    venue: Literal["simulator", "binance_testnet"]
    venue_fill_id: str
    quantity: Decimal
    filled_at: AwareDatetime


class PositionRecord(_Record):
    account_id: UUID
    symbol: str
    quantity: Decimal


class GatewayRecords(_Record):
    unpublished: int
    """Events of the Accounts that the relay has not put on the bus yet."""
    orders: list[OrderRecord]
    fills: list[FillRecord]
    positions: list[PositionRecord]


class BookedFill(_Record):
    account_id: UUID
    venue_fill_id: str
    booked_at: AwareDatetime
    changes: dict[str, Decimal]
    """What the fill and its fee added to each Asset held."""


class TradedAmount(_Record):
    """What everything but Cash movements and FX conversions added to a holding."""

    account_id: UUID
    asset: str
    amount: Decimal


class LedgerRecords(_Record):
    fills: list[BookedFill]
    traded: list[TradedAmount]
    positions: list[PositionRecord]


async def read_gateway(stack: Stack, account_ids: Collection[UUID]) -> GatewayRecords:
    answer = await query(stack, "gateway", _GATEWAY_SQL, account_ids)
    return GatewayRecords.model_validate_json(answer)


async def read_ledger(stack: Stack, account_ids: Collection[UUID]) -> LedgerRecords:
    answer = await query(stack, "ledger", _LEDGER_SQL, account_ids)
    return LedgerRecords.model_validate_json(answer)


async def read_simulator(stack: Stack, account_ids: Collection[UUID]) -> Audit:
    answer = await stack.execute(
        "simulator",
        *("/app/.venv/bin/python", "-m", "meridian.simulator.audit"),
        *(str(account_id) for account_id in account_ids),
        timeout_seconds=_AUDIT_TIMEOUT_SECONDS,
    )
    return Audit.model_validate_json(answer)


async def read_known_accounts(stack: Stack, account_ids: Collection[UUID]) -> set[UUID]:
    """Those of the Accounts that the project's own gateway has."""
    sql = "SELECT id FROM accounts WHERE id = ANY(:'accounts'::uuid[])"
    return {UUID(line) for line in (await query(stack, "gateway", sql, account_ids)).split()}


async def read_database_time(stack: Stack) -> datetime:
    answer = await query(stack, "gateway", "SELECT to_json(clock_timestamp()) #>> '{}'", ())
    return datetime.fromisoformat(answer.strip())


async def query(stack: Stack, database: str, sql: str, account_ids: Collection[UUID]) -> str:
    """Run the statement as the database's owner. It names the Accounts as `:'accounts'::uuid[]`."""
    accounts = "{" + ",".join(str(account_id) for account_id in account_ids) + "}"
    return await stack.execute(
        f"{database}-db",
        *("psql", "--no-psqlrc", "-U", f"{database}_owner", "-d", database, "-qtA"),
        *("-v", "ON_ERROR_STOP=1"),
        # Not as an argument, whose length Linux limits.
        stdin=f"\\set accounts '{accounts}'\n{sql}",
    )


def of_account[T: (OrderRecord, FillRecord, PositionRecord, BookedFill, TradedAmount)](
    records: Sequence[T], account_id: UUID
) -> list[T]:
    return [record for record in records if record.account_id == account_id]
