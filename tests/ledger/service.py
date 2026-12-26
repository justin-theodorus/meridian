"""The Ledger as deployed: its own process, fed only through the bus."""

import subprocess
import sys
from collections.abc import Iterable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
from confluent_kafka import Consumer, KafkaError, Message, Producer, TopicPartition
from processes import TIMEOUT_SECONDS, running, until
from psycopg.rows import DictRow, dict_row

from meridian.bus import BusEvent, FillEvent, Topic, VenueGrantEvent, VenueResetEvent, encode_event
from meridian.ledger import CONSUMER_NAME, AssetBalance, Position, read_balances, read_positions

LEDGER_COMMAND = Path(sys.executable).with_name("meridian-ledger")


def fill(
    account_id: UUID,
    side: str,
    quantity: str,
    price: str,
    *,
    symbol: str = "BTCUSDT",
    fee: str = "0",
    fee_asset: str = "USDT",
) -> FillEvent:
    return FillEvent.model_validate(
        {
            "event_id": uuid4(),
            "account_id": account_id,
            "order_id": uuid4(),
            "symbol": symbol,
            "side": side,
            "venue": "simulator",
            "venue_fill_id": str(uuid4()),
            "price": price,
            "quantity": quantity,
            "fee": fee,
            "fee_asset": fee_asset,
            "filled_at": datetime.now(UTC),
        }
    )


def grant(account_id: UUID, **balances: str) -> VenueGrantEvent:
    return VenueGrantEvent.model_validate(
        {
            "event_id": uuid4(),
            "account_id": account_id,
            "venue": "binance_testnet",
            "balances": balances,
            "granted_at": datetime.now(UTC),
        }
    )


def reset(account_id: UUID, **balances: str) -> VenueResetEvent:
    opening = grant(account_id, **balances)
    return VenueResetEvent.model_validate(opening.model_dump(exclude={"event_type"}))


def periods(
    ledger: "LedgerService", account_id: UUID
) -> list[tuple[datetime, datetime | None, list[str]]]:
    """Each Reconciliation period's start, end and Venue fill IDs, oldest first."""
    rows = ledger.query(
        """
        SELECT started_at, ended_at, array(
            SELECT venue_fill_id FROM journal_entries e
            WHERE e.owner_account_id = p.owner_account_id AND e.kind = 'fill'
              AND e.id > coalesce(p.follows_entry_id, 0)
              AND e.id <= coalesce(p.next_follows_entry_id, e.id)
            ORDER BY e.id)
        FROM (SELECT *, lead(follows_entry_id) OVER (ORDER BY id) AS next_follows_entry_id
              FROM reconciliation_periods WHERE owner_account_id = %s) p
        ORDER BY id
        """,
        account_id,
    )
    return [(started_at, ended_at, fills) for started_at, ended_at, fills in rows]


@dataclass(frozen=True)
class LedgerDatabaseUrls:
    owner: str
    app: str


class LedgerService:
    """Feeds events in and reads the books back out."""

    def __init__(self, database: LedgerDatabaseUrls, bus: str) -> None:
        self.database = database
        self.bus = bus
        self._producer = Producer({"bootstrap.servers": bus})
        # Only asks what the Ledger has committed; it never joins the group.
        self._offsets = Consumer({"bootstrap.servers": bus, "group.id": CONSUMER_NAME})
        self._ends: dict[int, int] = {}
        self._running: AbstractContextManager[subprocess.Popen[bytes]] | None = None
        self._process: subprocess.Popen[bytes] | None = None
        # The Ledger can only subscribe to a topic that exists, as in the Compose stack.
        self._producer.list_topics(Topic.FILLS.value, timeout=TIMEOUT_SECONDS)

    def start(self) -> subprocess.Popen[bytes]:
        self._running = running(
            LEDGER_COMMAND,
            "consume",
            MERIDIAN_LEDGER_DATABASE_URL=self.database.app,
            MERIDIAN_KAFKA_BOOTSTRAP_SERVERS=self.bus,
        )
        self._process = self._running.__enter__()
        return self._process

    def kill(self) -> None:
        assert self._running is not None
        self._running.__exit__(None, None, None)
        self._process = None

    def deliver(self, events: Iterable[BusEvent]) -> None:
        """Put the events on the bus in this order, without waiting for the Ledger."""
        for event in events:
            self._producer.produce(
                Topic.FILLS.value,
                key=str(event.account_id),
                value=encode_event(event),
                on_delivery=self._note_delivery,
            )
        assert self._producer.flush(TIMEOUT_SECONDS) == 0

    def deliver_raw(
        self, account_id: UUID, value: bytes | None, headers: Mapping[str, str] | None = None
    ) -> None:
        """Put what need not be an event on the bus, keyed as the Account's."""
        self._producer.produce(
            Topic.FILLS.value,
            key=str(account_id),
            value=value,
            headers=dict(headers or {}),
            on_delivery=self._note_delivery,
        )
        assert self._producer.flush(TIMEOUT_SECONDS) == 0

    def book(self, events: Iterable[BusEvent]) -> None:
        """Deliver the events, and return once the Ledger is done with every delivery."""
        self.deliver(events)
        self.wait_until_caught_up()

    def wait_until_caught_up(self) -> None:
        # The committed offset, unlike the processed event IDs, also covers skipped redeliveries.
        def is_caught_up() -> bool:
            assert self._process is not None
            assert self._process.poll() is None, "the Ledger stopped"
            partitions = [TopicPartition(Topic.FILLS.value, number) for number in self._ends]
            committed = self._offsets.committed(partitions, timeout=TIMEOUT_SECONDS)
            return all(each.offset >= self._ends[each.partition] for each in committed)

        until(is_caught_up, "the Ledger has caught up with the bus")

    def _note_delivery(self, error: KafkaError | None, message: Message) -> None:
        assert error is None, error
        partition, offset = message.partition(), message.offset()
        assert partition is not None
        assert offset is not None
        self._ends[partition] = offset + 1

    def entry_count(self, account_id: UUID) -> int:
        [(count,)] = self.query(
            "SELECT count(*) FROM journal_entries WHERE owner_account_id = %s", account_id
        )
        return int(count)

    def query(self, sql: str, *parameters: object) -> list[tuple[Any, ...]]:
        """Read as the owner, whom row-level security does not hide anything from."""
        with psycopg.connect(self.database.owner) as connection:
            return connection.execute(sql.encode(), parameters).fetchall()

    def balances(self, account_id: UUID) -> dict[str, AssetBalance]:
        with self._read() as connection:
            return {each.asset: each for each in read_balances(connection, account_id)}

    def holdings(self, account_id: UUID) -> dict[str, Decimal]:
        return {asset: balance.holding for asset, balance in self.balances(account_id).items()}

    def positions(self, account_id: UUID) -> dict[str, Position]:
        with self._read() as connection:
            return {each.symbol: each for each in read_positions(connection, account_id)}

    def _read(self) -> psycopg.Connection[DictRow]:
        return psycopg.Connection[DictRow].connect(self.database.app, row_factory=dict_row)
