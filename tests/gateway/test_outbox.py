"""Order and fill events, from the transaction that makes the change to a consumer of the bus."""

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import Any, get_args
from uuid import uuid4

import psycopg
import pytest
from confluent_kafka import OFFSET_BEGINNING, Consumer, TopicPartition
from fastapi.testclient import TestClient
from pydantic import ValidationError

from meridian.bus import FillEvent, OrderEvent, VenueGrantEvent, decode_event
from meridian.gateway._order_status import OrderStatus
from meridian.gateway.venue import OrderType, Side, Symbol, TimeInForce, VenueRejectedError

from . import sample_consumer
from .conftest import GatewayDatabaseUrls
from .fake_binance import API_KEY, API_SECRET
from .fake_venue import FakeVenue
from .saved_events import outbox, query
from .trader import MARKET_SELL, Trader

BUS_TIMEOUT_SECONDS = 60


def until(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + BUS_TIMEOUT_SECONDS
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting until {what}"
        time.sleep(0.05)


def statuses(database: GatewayDatabaseUrls) -> list[tuple[str, str]]:
    return [(event["status"], event["filled_quantity"]) for event in outbox(database, "orders")]


def unpublished(database: GatewayDatabaseUrls) -> int:
    [(count,)] = query(database.owner, "SELECT count(*) FROM outbox WHERE published_at IS NULL")
    return int(count)


def messages(bus: str, topic: str, account_id: str) -> list[tuple[int, dict[str, Any]]]:
    """Every (partition, event) on the topic keyed by the Account, as the bus holds them now."""
    consumer = Consumer({"bootstrap.servers": bus, "group.id": f"reader-{uuid4()}"})
    try:
        partitions = [
            TopicPartition(topic, number, OFFSET_BEGINNING)
            for number in consumer.list_topics(topic, timeout=10).topics[topic].partitions
        ]
        remaining = sum(
            high - low
            for low, high in (consumer.get_watermark_offsets(each, 10) for each in partitions)
        )
        consumer.assign(partitions)
        found = []
        for _ in range(remaining):
            message = consumer.poll(BUS_TIMEOUT_SECONDS)
            assert message is not None, "the bus did not deliver what it holds"
            assert message.error() is None, message.error()
            partition, key, value = message.partition(), message.key(), message.value()
            assert partition is not None
            assert value is not None
            if key == account_id.encode():
                found.append((partition, json.loads(value)))
        return found
    finally:
        consumer.close()


@contextmanager
def running(*command: str | Path, **environment: str) -> Iterator[subprocess.Popen[bytes]]:
    process = subprocess.Popen(command, env={**os.environ, **environment})
    try:
        yield process
    finally:
        process.kill()
        process.wait()


@pytest.fixture
def relay(database: GatewayDatabaseUrls, bus: str) -> Callable[..., Any]:
    """Run the outbox relay as its own process, as deployed, for the length of a context."""

    def start() -> Any:
        return running(
            Path(sys.executable).with_name("meridian-gateway"),
            "relay",
            MERIDIAN_GATEWAY_RELAY_DATABASE_URL=database.relay,
            MERIDIAN_KAFKA_BOOTSTRAP_SERVERS=bus,
        )

    return start


def test_every_order_and_fill_change_is_written_to_the_outbox(
    trader: Trader, fake_venue: FakeVenue, database: GatewayDatabaseUrls
) -> None:
    ref = trader.place()
    fake_venue.fill(ref, "0.5", fill_id="first")
    trader.cancel(ref)
    fake_venue.fill(ref, "0.25", fill_id="second")
    fake_venue.confirm_cancel(ref, reason="asked")

    assert statuses(database) == [
        ("PENDING_SEND", "0.00000000"),
        ("ACCEPTED", "0.00000000"),
        ("PARTIALLY_FILLED", "0.50000000"),
        ("PENDING_CANCEL", "0.50000000"),
        ("PENDING_CANCEL", "0.75000000"),
        ("CANCELED", "0.75000000"),
    ]
    last = outbox(database, "orders")[-1]
    assert last["order_id"] == ref.venue_client_order_id
    assert last["account_id"] == trader.account_id
    assert last["reason"] == "asked"
    fills = outbox(database, "fills")
    assert [(fill["venue_fill_id"], fill["quantity"]) for fill in fills] == [
        ("first", "0.50000000"),
        ("second", "0.25000000"),
    ]
    assert fills[0] == {
        "event_type": "fill_recorded",
        "event_id": fills[0]["event_id"],
        "account_id": trader.account_id,
        "order_id": ref.venue_client_order_id,
        "symbol": "BTCUSDT",
        "side": "BUY",
        "venue": "simulator",
        "venue_fill_id": "first",
        "price": "60000.00000000",
        "quantity": "0.50000000",
        "fee": "0.01",
        "fee_asset": "USDT",
        "filled_at": fills[0]["filled_at"],
    }
    assert isinstance(decode_event(json.dumps(last).encode()), OrderEvent)
    assert isinstance(decode_event(json.dumps(fills[0]).encode()), FillEvent)


def test_opening_venue_grant_is_published_ahead_of_the_accounts_fills(
    signed_in: Callable[[str], TestClient],
    database: GatewayDatabaseUrls,
    bus: str,
    relay: Callable[..., Any],
) -> None:
    credentials = {"api_key": API_KEY, "api_secret": API_SECRET}
    created = signed_in("justin").post(
        "/v1/accounts", json={"venue": "binance_testnet", "venue_credentials": credentials}
    )
    account_id = created.json()["id"]

    with relay():
        until(lambda: unpublished(database) == 0, "the outbox is published")

    # The fills topic, because only events on one topic keep their order.
    [(_, grant)] = messages(bus, "fills", account_id)
    assert grant == {
        "event_type": "venue_granted",
        "event_id": grant["event_id"],
        "account_id": account_id,
        "venue": "binance_testnet",
        "balances": {"BTC": "1.00000000", "USDT": "10000.00000000"},
        "granted_at": grant["granted_at"],
    }
    assert isinstance(decode_event(json.dumps(grant).encode()), VenueGrantEvent)


def test_account_whose_grant_event_cannot_be_saved_is_not_created(
    signed_in: Callable[[str], TestClient], database: GatewayDatabaseUrls
) -> None:
    client = signed_in("justin")
    with psycopg.connect(database.owner) as connection:
        connection.execute("REVOKE INSERT ON outbox FROM gateway_app")
    credentials = {"api_key": API_KEY, "api_secret": API_SECRET}

    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        client.post(
            "/v1/accounts", json={"venue": "binance_testnet", "venue_credentials": credentials}
        )

    assert client.get("/v1/accounts").json() == []
    assert query(database.owner, "SELECT * FROM venue_grants") == []


def test_every_way_an_order_ends_is_written_to_the_outbox(
    trader: Trader, fake_venue: FakeVenue, database: GatewayDatabaseUrls
) -> None:
    fake_venue.fill(trader.place(), "1.5")
    fake_venue.expire(trader.place(MARKET_SELL))
    fake_venue.next_submit_error = VenueRejectedError("no funds")
    trader.place()

    ends = [
        status
        for status, _ in statuses(database)
        if status not in ("PENDING_SEND", "ACCEPTED", "PARTIALLY_FILLED")
    ]
    assert ends == ["FILLED", "EXPIRED", "REJECTED"]


def test_what_changes_nothing_writes_no_event(
    trader: Trader, fake_venue: FakeVenue, database: GatewayDatabaseUrls
) -> None:
    trader.submit(key="retried")
    trader.submit(key="retried")
    ref = trader.place()
    fake_venue.fill(ref, "1.5", fill_id="again")
    before = [outbox(database, topic) for topic in ("orders", "fills")]

    fake_venue.fill(ref, "1.5", fill_id="again")
    trader.cancel(ref)
    fake_venue.expire(ref)

    assert [outbox(database, topic) for topic in ("orders", "fills")] == before
    assert [len(events) for events in before] == [5, 1]


def test_change_whose_event_cannot_be_saved_is_not_saved_either(
    trader: Trader, fake_venue: FakeVenue, database: GatewayDatabaseUrls
) -> None:
    ref = trader.place()
    with psycopg.connect(database.owner) as connection:
        connection.execute("REVOKE INSERT ON outbox FROM gateway_app")

    fake_venue.fill(ref, "0.5")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        trader.submit()
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        trader.cancel(ref)

    [order] = trader.list()
    assert (order["status"], order["filled_quantity"]) == ("ACCEPTED", "0")
    assert query(database.owner, "SELECT * FROM fills") == []


def test_one_accounts_events_are_numbered_in_the_order_they_commit(
    trader: Trader, database: GatewayDatabaseUrls
) -> None:
    with psycopg.connect(database.owner) as connection:
        connection.execute(
            """
            CREATE FUNCTION slow_commit() RETURNS trigger LANGUAGE plpgsql AS
                $$ BEGIN PERFORM pg_sleep(1); RETURN NULL; END $$;
            CREATE CONSTRAINT TRIGGER slow_commit AFTER INSERT ON outbox
                DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
                WHEN (NEW.payload LIKE '%BTCUSDT%') EXECUTE FUNCTION slow_commit();
            """
        )

    with ThreadPoolExecutor() as pool:
        slow = pool.submit(trader.submit)
        until(
            lambda: bool(
                query(database.owner, "SELECT 1 FROM pg_stat_activity WHERE wait_event = 'PgSleep'")
            ),
            "the first submit is committing",
        )
        assert trader.submit(MARKET_SELL).status_code == 201
        committed = [event["symbol"] for event in outbox(database, "orders")]
        assert slow.result().status_code == 201

    assert committed[0] == "BTCUSDT"


def test_outbox_is_closed_to_the_gateway_and_is_all_the_relay_sees(
    trader: Trader, database: GatewayDatabaseUrls
) -> None:
    trader.place()

    for url, statement in [
        (database.app, "SELECT * FROM outbox"),
        (database.app, "UPDATE outbox SET published_at = now()"),
        (database.relay, "SELECT * FROM orders"),
        (database.relay, "UPDATE outbox SET payload = ''"),
        (database.relay, "DELETE FROM outbox"),
    ]:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            query(url, statement)


def test_relay_publishes_each_event_once_to_its_topic_in_order(
    trader: Trader,
    new_trader: Callable[[str], Trader],
    fake_venue: FakeVenue,
    database: GatewayDatabaseUrls,
    bus: str,
    relay: Callable[..., Any],
) -> None:
    other = new_trader("other")
    with relay():
        for each in (trader, other, trader):
            ref = each.place()
            fake_venue.fill(ref, "0.5")
            fake_venue.fill(ref, "1")
        until(lambda: unpublished(database) == 0, "the outbox is published")

    for topic in ("orders", "fills"):
        for account_id in (trader.account_id, other.account_id):
            published = messages(bus, topic, account_id)
            saved = [e for e in outbox(database, topic) if e["account_id"] == account_id]
            assert [event for _, event in published] == saved
            assert len({partition for partition, _ in published}) == 1


def test_relay_reconnects_after_losing_its_database_connection(
    trader: Trader, database: GatewayDatabaseUrls, bus: str, relay: Callable[..., Any]
) -> None:
    with relay() as process:
        trader.place()
        until(lambda: unpublished(database) == 0, "the outbox is published")
        query(
            database.owner,
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE usename = 'gateway_relay' AND datname = current_database()",
        )
        trader.place()
        until(lambda: unpublished(database) == 0, "the outbox is published again")

        assert process.poll() is None
    assert len(messages(bus, "orders", trader.account_id)) == 4


def test_relay_stops_cleanly_when_asked(
    trader: Trader, database: GatewayDatabaseUrls, relay: Callable[..., Any]
) -> None:
    trader.place()
    with relay() as process:
        until(lambda: unpublished(database) == 0, "the outbox is published")
        process.terminate()
        assert process.wait(BUS_TIMEOUT_SECONDS) == 0


def test_relay_killed_mid_publish_redelivers_and_a_consumer_counts_each_event_once(
    trader: Trader,
    fake_venue: FakeVenue,
    database: GatewayDatabaseUrls,
    consumer_database: str,
    bus: str,
    relay: Callable[..., Any],
) -> None:
    ref = trader.place()
    fake_venue.fill(ref, "0.5")
    fake_venue.fill(ref, "0.5")

    # Holding the rows stops the relay between publishing them and marking them published.
    with psycopg.connect(database.owner) as holder:
        holder.execute("SELECT 1 FROM outbox FOR UPDATE")
        with relay() as process:
            until(
                lambda: bool(
                    query(
                        database.owner,
                        "SELECT 1 FROM pg_stat_activity WHERE usename = 'gateway_relay' "
                        "AND datname = current_database() AND wait_event_type = 'Lock'",
                    )
                ),
                "the relay is marking what it published",
            )
            process.kill()
            process.wait()
    saved = outbox(database, "fills")
    assert [event for _, event in messages(bus, "fills", trader.account_id)] == saved
    assert unpublished(database) > 0

    sample_consumer.create_tables(consumer_database)
    consumer = (
        *(sys.executable, sample_consumer.__file__, f"sample-{uuid4()}"),
        *(bus, consumer_database),
    )

    def fees() -> list[tuple[Any, ...]]:
        return query(
            consumer_database,
            "SELECT fills, total::text FROM fees WHERE account_id = %s",
            trader.account_id,
        )

    with running(*consumer):
        until(lambda: fees() == [(2, "0.02")], "the consumer has counted the first delivery")
        with relay():
            until(lambda: unpublished(database) == 0, "the outbox is published")
            fake_venue.fill(ref, "0.5")
            until(lambda: fees() == [(3, "0.03")], "the consumer has counted the last fill")

    delivered = [event for _, event in messages(bus, "fills", trader.account_id)]
    assert delivered == [*saved, *outbox(database, "fills")]


def test_consumer_whose_handler_fails_gets_the_event_again(
    trader: Trader,
    fake_venue: FakeVenue,
    database: GatewayDatabaseUrls,
    consumer_database: str,
    bus: str,
    relay: Callable[..., Any],
) -> None:
    fake_venue.fill(trader.place(), "0.5")
    with relay():
        until(lambda: unpublished(database) == 0, "the outbox is published")
    sample_consumer.create_tables(consumer_database)
    with psycopg.connect(consumer_database) as connection:
        connection.execute("ALTER TABLE fees RENAME TO not_ready")
    consumer = (
        *(sys.executable, sample_consumer.__file__, f"sample-{uuid4()}"),
        *(bus, consumer_database),
    )

    with running(*consumer) as process:
        assert process.wait(BUS_TIMEOUT_SECONDS) != 0
    [fill] = outbox(database, "fills")
    processed = "SELECT * FROM processed_events WHERE event_id = %s"
    assert query(consumer_database, processed, fill["event_id"]) == []
    with psycopg.connect(consumer_database) as connection:
        connection.execute("ALTER TABLE not_ready RENAME TO fees")

    with running(*consumer):
        until(
            lambda: bool(
                query(
                    consumer_database,
                    "SELECT 1 FROM fees WHERE account_id = %s AND fills = 1",
                    trader.account_id,
                )
            ),
            "the consumer has counted the fill",
        )


@pytest.mark.parametrize(
    ("field", "values"),
    [
        ("symbol", Symbol),
        ("side", Side),
        ("type", OrderType),
        ("time_in_force", TimeInForce),
        ("status", OrderStatus),
    ],
)
def test_order_events_know_every_value_the_gateway_uses(field: str, values: type[StrEnum]) -> None:
    # The bus keeps its own lists, and a value missing there would fail every submit that uses it.
    assert set(get_args(OrderEvent.model_fields[field].annotation)) == set(values)


@pytest.mark.parametrize("message", [b"", b"{}", b'{"event_type": "unknown"}'])
def test_invalid_events_are_refused(message: bytes) -> None:
    with pytest.raises(ValidationError):
        decode_event(message)
