"""Events the Ledger can never book go to the dead-letter topic, and it carries on (ADR 0016)."""

import json
from collections.abc import Callable
from contextlib import closing
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from confluent_kafka import OFFSET_BEGINNING, Consumer, Message, TopicPartition
from message_bus import mock_bus
from processes import TIMEOUT_SECONDS, running, until
from telemetry_tools import free_port, sample, scrape

from meridian.bus import FillEvent, OrderEvent, Topic, encode_event

from .service import LEDGER_COMMAND, LedgerDatabaseUrls, LedgerService, fill, grant, reset


def dead_letters(bus: str, account_id: UUID) -> list[Message]:
    """Those keyed by the Account, oldest first."""
    topic = Topic.DEAD_LETTERS.value
    reader = Consumer({"bootstrap.servers": bus, "group.id": f"reader-{uuid4()}"})
    with closing(reader):
        partitions = [
            TopicPartition(topic, number, OFFSET_BEGINNING)
            for number in reader.list_topics(topic, timeout=TIMEOUT_SECONDS)
            .topics[topic]
            .partitions
        ]
        remaining = sum(
            high - low
            for low, high in (
                reader.get_watermark_offsets(each, TIMEOUT_SECONDS) for each in partitions
            )
        )
        reader.assign(partitions)
        found = []
        for _ in range(remaining):
            message = reader.poll(TIMEOUT_SECONDS)
            assert message is not None, "the bus did not deliver what it holds"
            assert message.error() is None, message.error()
            found.append(message)
    return [each for each in found if each.key() == str(account_id).encode()]


def headers(message: Message) -> dict[str, str]:
    pairs = cast(list[tuple[str, bytes]], message.headers() or [])
    return {name: value.decode() for name, value in pairs}


def changed(event: FillEvent, **fields: Any) -> bytes:
    return json.dumps(json.loads(encode_event(event)) | fields).encode()


def without_price(account_id: UUID) -> bytes:
    event = json.loads(encode_event(fill(account_id, "BUY", "1", "100")))
    del event["price"]
    return json.dumps(event).encode()


def an_order(account_id: UUID) -> bytes:
    return encode_event(
        OrderEvent.model_validate(
            {
                **{"event_id": uuid4(), "account_id": account_id, "order_id": uuid4()},
                **{"symbol": "BTCUSDT", "side": "BUY", "type": "LIMIT", "time_in_force": "GTC"},
                **{"price": "1", "quantity": "1", "filled_quantity": "0", "status": "ACCEPTED"},
                **{"reason": None, "acknowledged_at": None},
                **{"created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"},
            }
        )
    ).encode()


@pytest.mark.parametrize(
    ("make", "reason"),
    [
        pytest.param(lambda _: b"not JSON", "Invalid JSON", id="not-json"),
        pytest.param(lambda _: b"x" * 999_900, "Invalid JSON", id="as-large-as-can-be-sent"),
        pytest.param(lambda _: None, "Invalid JSON", id="no-value"),
        pytest.param(without_price, "fill_recorded.price: Field required", id="missing-field"),
        pytest.param(
            lambda account: changed(fill(account, "BUY", "1", "100"), event_type="split"),
            "'split'",
            id="unknown-type",
        ),
        pytest.param(
            lambda account: changed(fill(account, "BUY", "1", "100"), price="1e999999"),
            "fill_recorded.price",
            id="amount-beyond-any-real-one",
        ),
        pytest.param(
            lambda account: changed(fill(account, "BUY", "0", "100")),
            "no positive quantity and price",
            id="no-quantity",
        ),
        pytest.param(
            lambda account: changed(fill(account, "BUY", "1", "100"), fee="1", fee_asset="B\0B"),
            "fill_recorded.fee_asset",
            id="text-the-database-cannot-store",
        ),
        pytest.param(
            lambda account: changed(fill(account, "BUY", "1", "100"), venue_fill_id="x" * 201),
            "fill_recorded.venue_fill_id",
            id="text-too-long-to-index",
        ),
        pytest.param(an_order, "order_changed", id="event-of-another-topic"),
    ],
)
def test_event_that_can_never_be_booked_is_set_aside_and_later_ones_are_booked(
    make: Callable[[UUID], bytes | None], reason: str, ledger: LedgerService, account_id: UUID
) -> None:
    unusable = make(account_id)
    before = fill(account_id, "BUY", "1", "100")
    after = fill(account_id, "SELL", "1", "110")

    ledger.deliver([before])
    ledger.deliver_raw(account_id, unusable, {"traceparent": "kept"})
    ledger.book([after])

    assert ledger.holdings(account_id) == {"BTC": Decimal(0), "USDT": Decimal(10)}
    assert ledger.entry_count(account_id) == 2
    [letter] = dead_letters(ledger.bus, account_id)
    assert letter.value() == unusable
    described = headers(letter)
    assert reason in described.pop("dead-letter-reason")
    assert int(described.pop("dead-letter-offset")) >= 0
    assert int(described.pop("dead-letter-partition")) >= 0
    assert described == {
        "traceparent": "kept",
        "dead-letter-consumer": "ledger",
        "dead-letter-topic": "fills",
    }


def test_refused_event_leaves_nothing_behind_and_can_be_delivered_again(
    ledger: LedgerService, account_id: UUID
) -> None:
    good = fill(account_id, "BUY", "1", "100")
    ledger.deliver_raw(account_id, changed(good, quantity="0"))
    ledger.wait_until_caught_up()
    assert ledger.positions(account_id) == {}

    ledger.book([good])

    assert ledger.holdings(account_id) == {"BTC": Decimal(1), "USDT": Decimal(-100)}


def test_venue_fill_that_is_already_booked_is_set_aside(
    ledger: LedgerService, account_id: UUID
) -> None:
    first = fill(account_id, "BUY", "1", "100")
    again = first.model_copy(update={"event_id": uuid4()})

    ledger.book([first, again])

    assert ledger.holdings(account_id) == {"BTC": Decimal(1), "USDT": Decimal(-100)}
    [letter] = dead_letters(ledger.bus, account_id)
    assert "already booked" in headers(letter)["dead-letter-reason"]


def test_redelivered_event_that_was_booked_is_not_a_dead_letter(
    ledger: LedgerService, account_id: UUID
) -> None:
    event = fill(account_id, "BUY", "1", "100")

    ledger.book([event, event])

    assert dead_letters(ledger.bus, account_id) == []


@pytest.mark.parametrize("make", [grant, reset])
def test_unusable_venue_grant_or_reset_does_not_stop_the_ledger(
    make: Callable[..., Any], ledger: LedgerService, account_id: UUID
) -> None:
    event = json.loads(encode_event(make(account_id, USDT="100"))) | {"balances": {"USDT": "x"}}

    ledger.deliver_raw(account_id, json.dumps(event).encode())
    ledger.book([fill(account_id, "BUY", "1", "100")])

    assert ledger.entry_count(account_id) == 1
    assert len(dead_letters(ledger.bus, account_id)) == 1


def test_failure_that_is_not_the_events_stops_the_ledger_and_loses_nothing(
    ledger_database: LedgerDatabaseUrls, account_id: UUID
) -> None:
    with mock_bus() as bus:
        ledger = LedgerService(ledger_database, bus)
        with psycopg.connect(ledger_database.owner) as connection:
            connection.execute("REVOKE INSERT ON postings FROM ledger_app")
        try:
            process = ledger.start()
            ledger.deliver([fill(account_id, "BUY", "1", "100")])
            assert process.wait(TIMEOUT_SECONDS) != 0
        finally:
            with psycopg.connect(ledger_database.owner) as connection:
                connection.execute("GRANT INSERT ON postings TO ledger_app")
            ledger.kill()
        assert dead_letters(bus, account_id) == []
        assert ledger.entry_count(account_id) == 0

        ledger.start()
        try:
            ledger.wait_until_caught_up()
        finally:
            ledger.kill()

    assert ledger.entry_count(account_id) == 1


def test_dead_letters_are_counted(ledger_database: LedgerDatabaseUrls, account_id: UUID) -> None:
    port = free_port()
    counted = 'meridian_dead_letters_total{consumer="ledger",topic="fills"}'
    with mock_bus() as bus:
        events = LedgerService(ledger_database, bus)
        with running(
            *(LEDGER_COMMAND, "consume"),
            MERIDIAN_LEDGER_DATABASE_URL=ledger_database.app,
            MERIDIAN_KAFKA_BOOTSTRAP_SERVERS=bus,
            MERIDIAN_METRICS_PORT=str(port),
        ):
            events.deliver([fill(account_id, "BUY", "1", "100")])
            until(lambda: events.entry_count(account_id) == 1, "the fill is booked")
            assert sample(scrape(port), counted) == 0

            events.deliver_raw(account_id, b"{}")
            events.deliver_raw(account_id, b"{}")
            until(lambda: sample(scrape(port), counted) == 2, "both are counted")
