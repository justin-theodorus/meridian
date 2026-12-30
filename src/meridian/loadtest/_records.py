"""What the stack itself says about a run: its databases, its CPU time and the gateway's metrics."""

import json
import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from meridian.chaos._records import query
from meridian.chaos._stack import Stack

SERVICES = (
    *("gateway", "gateway-db", "gateway-relay", "ledger", "ledger-api", "ledger-db"),
    *("redpanda", "simulator"),
)
_OPEN_ORDERS_SHOWN = 200

_ORDERS_SQL = """
SELECT id, account_id, idempotency_key, status,
  extract(epoch FROM created_at), extract(epoch FROM acknowledged_at)
FROM orders WHERE account_id = ANY(:'accounts'::uuid[]) AND created_at >= '{since}'
"""
_FILLS_SQL = """
SELECT f.order_id, extract(epoch FROM f.recorded_at - f.filled_at)
FROM fills f JOIN orders o ON o.id = f.order_id
WHERE f.account_id = ANY(:'accounts'::uuid[]) AND o.created_at >= '{since}'
"""
_GATEWAY_BACKLOG_SQL = f"""
WITH open_orders AS (
  SELECT id, account_id, created_at FROM orders
  WHERE account_id = ANY(:'accounts'::uuid[])
    AND status NOT IN ('FILLED', 'CANCELED', 'EXPIRED', 'REJECTED'))
SELECT json_build_object(
  'orders', (SELECT count(*) FROM orders WHERE account_id = ANY(:'accounts'::uuid[])),
  'open', (SELECT count(*) FROM open_orders),
  'oldest_open', (SELECT coalesce(json_agg(json_build_array(id, account_id)), '[]') FROM (
    SELECT id, account_id FROM open_orders ORDER BY created_at, id LIMIT {_OPEN_ORDERS_SHOWN}) o),
  'unpublished', (SELECT count(*) FROM outbox
                  WHERE published_at IS NULL AND account_id = ANY(:'accounts'::uuid[])),
  'fills', (SELECT count(*) FROM fills WHERE account_id = ANY(:'accounts'::uuid[])))
"""
_LEDGER_FILLS_SQL = """
SELECT count(*) FROM journal_entries
WHERE kind = 'fill' AND owner_account_id = ANY(:'accounts'::uuid[])
"""
_READ_METRICS = (
    "import os, urllib.request as r; "
    "print(r.urlopen('http://127.0.0.1:' + os.environ['MERIDIAN_METRICS_PORT'] + '/metrics')"
    ".read().decode())"
)
_ACK_BUCKET = re.compile(
    r'^meridian_order_to_ack_seconds_bucket\{le="([^"]+)",venue="simulator"\} (\S+)$', re.MULTILINE
)


@dataclass(frozen=True, slots=True)
class SavedOrder:
    """An Order as the gateway's database has it."""

    id: UUID
    account_id: UUID
    idempotency_key: str
    status: str
    created_at: float
    acknowledged_at: float | None
    """When the gateway began to save the Venue's answer. Both are by the database's clock."""


@dataclass(frozen=True, slots=True)
class RecordedFill:
    order_id: UUID
    delay_seconds: float
    """From the match, by the Simulator's clock, until the gateway began to save the fill, by the
    clock of its database."""


@dataclass(frozen=True, slots=True)
class Backlog:
    """What the stack still has to do for the Accounts."""

    orders: int
    """All that were ever saved, ended ones too."""
    open_orders: int
    oldest_open: dict[UUID, UUID]
    """The first of them, each with its Account."""
    unpublished: int
    unbooked: int

    @property
    def is_empty(self) -> bool:
        return not (self.open_orders or self.unpublished or self.unbooked)


async def read_orders(
    stack: Stack, account_ids: Collection[UUID], since: datetime
) -> list[SavedOrder]:
    answer = await query(stack, "gateway", _ORDERS_SQL.format(since=since.isoformat()), account_ids)
    return [_saved_order(line) for line in answer.splitlines()]


def _saved_order(line: str) -> SavedOrder:
    # Only an Idempotency key could hold the separator, so it is what is left in the middle.
    order_id, account_id, rest = line.split("|", 2)
    key, status, created_at, acknowledged_at = rest.rsplit("|", 3)
    return SavedOrder(
        UUID(order_id),
        UUID(account_id),
        key,
        status,
        float(created_at),
        float(acknowledged_at) if acknowledged_at else None,
    )


async def read_fills(
    stack: Stack, account_ids: Collection[UUID], since: datetime
) -> list[RecordedFill]:
    """The fills of the Orders that were created since then."""
    answer = await query(stack, "gateway", _FILLS_SQL.format(since=since.isoformat()), account_ids)
    lines = (line.split("|") for line in answer.splitlines())
    return [RecordedFill(UUID(order_id), float(seconds)) for order_id, seconds in lines]


async def read_backlog(stack: Stack, account_ids: Collection[UUID]) -> Backlog:
    gateway = json.loads(await query(stack, "gateway", _GATEWAY_BACKLOG_SQL, account_ids))
    booked = int(await query(stack, "ledger", _LEDGER_FILLS_SQL, account_ids))
    return Backlog(
        orders=gateway["orders"],
        open_orders=gateway["open"],
        oldest_open={UUID(order): UUID(account) for order, account in gateway["oldest_open"]},
        unpublished=gateway["unpublished"],
        unbooked=gateway["fills"] - booked,
    )


async def read_venues(stack: Stack, account_ids: Collection[UUID]) -> dict[UUID, str]:
    """The Venue of each of the Accounts that the project's own gateway has."""
    sql = "SELECT id, venue FROM accounts WHERE id = ANY(:'accounts'::uuid[])"
    lines = (await query(stack, "gateway", sql, account_ids)).splitlines()
    return {UUID(account_id): venue for account_id, venue in (line.split("|") for line in lines)}


async def read_submit_limit(stack: Stack) -> tuple[int, int]:
    """How many Orders an Account may submit at once, and the seconds in which they refill."""
    limit = await stack.execute("gateway", "printenv", "MERIDIAN_GATEWAY_SUBMIT_LIMIT")
    window = await stack.execute("gateway", "printenv", "MERIDIAN_GATEWAY_SUBMIT_WINDOW_SECONDS")
    return int(limit), int(window)


async def read_cpu_seconds(stack: Stack) -> dict[str, float]:
    """The CPU time each service has used since its container started."""
    seconds = {}
    for service in SERVICES:
        text = await stack.execute(service, "cat", "/sys/fs/cgroup/cpu.stat")
        usage = next(line.split()[1] for line in text.splitlines() if line.startswith("usage_usec"))
        seconds[service] = int(usage) / 1e6
    return seconds


async def read_ack_counts(stack: Stack) -> dict[float, float]:
    """The gateway's own histogram of order-to-ack: how many took at most so many seconds."""
    text = await stack.execute("gateway", "python", "-c", _READ_METRICS)
    return {float(bound): float(count) for bound, count in _ACK_BUCKET.findall(text)}
