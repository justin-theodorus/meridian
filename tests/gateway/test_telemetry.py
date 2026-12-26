"""One Order's trace and every service's metrics, with each service as a process, as deployed."""

import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fake_binance import trade
from ledger.service import LEDGER_COMMAND, LedgerDatabaseUrls
from message_bus import mock_bus
from processes import running, until
from telemetry_tools import TraceCollector, free_port, sample, scrape, trace_collector

from . import traced_gateway
from .conftest import MASTER_KEY, PASSWORD, GatewayDatabaseUrls
from .fake_binance import API_KEY, API_SECRET, BINANCE_ACCOUNT, FakeBinance
from .live_simulator import live_simulator

GATEWAY_COMMAND = Path(sys.executable).with_name("meridian-gateway")
ORDERS_ROUTE = "/v1/accounts/{account_id}/orders"
SUBMIT = f"POST {ORDERS_ROUTE}"


def limit_buy(price: str) -> dict[str, str]:
    return {
        "symbol": "BTCUSDT",
        "side": "BUY",
        "type": "LIMIT",
        "price": price,
        "quantity": "1",
    }


def submit(client: httpx.Client, account: str, price: str) -> str:
    response = client.post(
        f"{account}/orders", json=limit_buy(price), headers={"Idempotency-Key": str(uuid4())}
    )
    assert response.status_code == 201, response.text
    order_id: str = response.json()["id"]
    return order_id


def wait_for_status(client: httpx.Client, account: str, order_id: str, status: str) -> None:
    def has_arrived() -> bool:
        orders: list[dict[str, Any]] = client.get(f"{account}/orders").json()
        return any(each["id"] == order_id and each["status"] == status for each in orders)

    until(has_arrived, f"the Order is {status}")


def sign_in(client: httpx.Client) -> None:
    signed_in = client.post("/v1/sessions", json={"username": "justin", "password": PASSWORD})
    assert signed_in.status_code == 201, signed_in.text


@pytest.fixture
def collector() -> Iterator[TraceCollector]:
    with trace_collector() as collector:
        yield collector


@pytest.fixture
def run_gateway_process(
    database: GatewayDatabaseUrls, fake_binance: FakeBinance, collector: TraceCollector
) -> Callable[[str], AbstractContextManager[tuple[httpx.Client, int]]]:
    """Run the gateway on a Simulator; give a client of it and the port of its metrics."""

    @contextmanager
    def run(simulator_url: str) -> Iterator[tuple[httpx.Client, int]]:
        port, metrics_port = free_port(), free_port()
        with (
            running(
                *(sys.executable, traced_gateway.__file__, str(port)),
                *(fake_binance.url, fake_binance.websocket_url),
                MERIDIAN_GATEWAY_DATABASE_URL=database.app,
                MERIDIAN_GATEWAY_MASTER_KEY=MASTER_KEY.hex(),
                MERIDIAN_GATEWAY_COOKIE_SECURE="false",
                MERIDIAN_SIMULATOR_URL=simulator_url,
                MERIDIAN_METRICS_PORT=str(metrics_port),
                **collector.environment(),
            ),
            httpx.Client(base_url=f"http://127.0.0.1:{port}") as client,
        ):

            def is_up() -> bool:
                try:
                    return client.get("/healthz").is_success
                except httpx.TransportError:
                    return False

            until(is_up, "the gateway is up")
            yield client, metrics_port

    return run


def test_one_trace_spans_an_order_from_submit_to_ledger_across_a_gateway_restart(
    tmp_path: Path,
    database: GatewayDatabaseUrls,
    ledger_database: LedgerDatabaseUrls,
    create_user: Callable[..., None],
    collector: TraceCollector,
    run_gateway_process: Callable[[str], AbstractContextManager[tuple[httpx.Client, int]]],
) -> None:
    create_user("justin")
    relay_metrics, ledger_metrics = free_port(), free_port()
    with (
        live_simulator(tmp_path / "tape") as simulator,
        simulator.running(),
        # Not the shared bus, whose fills come from many gateways that repeat Venue fill IDs.
        mock_bus() as bus,
        running(
            *(GATEWAY_COMMAND, "relay"),
            MERIDIAN_GATEWAY_RELAY_DATABASE_URL=database.relay,
            MERIDIAN_KAFKA_BOOTSTRAP_SERVERS=bus,
            MERIDIAN_METRICS_PORT=str(relay_metrics),
            **collector.environment(),
        ),
    ):
        with run_gateway_process(simulator.url) as (client, gateway_metrics):
            sign_in(client)
            account_id = client.post("/v1/accounts", json={"venue": "simulator"}).json()["id"]
            account = f"/v1/accounts/{account_id}"
            order_id = submit(client, account, "100.5")
            wait_for_status(client, account, order_id, "ACCEPTED")
            collector.wait_for("send Order", order_id=order_id)
            metrics = scrape(gateway_metrics)
            assert client.get("/metrics").status_code == 404

        with run_gateway_process(simulator.url) as (client, _):
            sign_in(client)
            simulator.send_market(trade("BTCUSDT", 1, price="100", size="0.1"))
            wait_for_status(client, account, order_id, "FILLED")
            # The process is killed next, with whatever it has not exported.
            collector.wait_for("record FillReported", order_id=order_id)

        with running(
            *(LEDGER_COMMAND, "consume"),
            MERIDIAN_LEDGER_DATABASE_URL=ledger_database.app,
            MERIDIAN_KAFKA_BOOTSTRAP_SERVERS=bus,
            MERIDIAN_METRICS_PORT=str(ledger_metrics),
            **collector.environment(),
        ):
            booked = collector.wait_for("process fill_recorded", account_id=account_id)
            submitted = collector.wait_for(SUBMIT, order_id=order_id)
            sent = collector.wait_for("send Order", order_id=order_id)
            assert collector.ancestors(booked) == [
                ("gateway", SUBMIT),
                ("gateway", "record FillReported"),
                ("gateway-relay", "publish fills"),
                ("ledger", "process fill_recorded"),
            ]
            assert booked.trace_id == submitted.trace_id
            assert collector.ancestors(sent) == [("gateway", SUBMIT), ("gateway", "send Order")]

            processed = 'consumer="ledger",event_type="fill_recorded",outcome="applied"'
            count = f"meridian_event_processing_seconds_count{{{processed}}}"
            assert sample(scrape(ledger_metrics), count) == 1
            relayed = 'meridian_outbox_publish_delay_seconds_count{topic="fills"}'
            assert sample(scrape(relay_metrics), relayed) == 1

    to_ack = "meridian_order_to_ack_seconds"
    assert sample(metrics, f'{to_ack}_count{{venue="simulator"}}') == 1
    assert 0 < sample(metrics, f'{to_ack}_sum{{venue="simulator"}}') < 10
    accepted = 'meridian_order_sends_total{outcome="accepted",venue="simulator"}'
    assert sample(metrics, accepted) == 1
    requests = "http_server_request_duration_seconds_count"
    answered = f'{requests}{{method="POST",route="{ORDERS_ROUTE}",status="201"}}'
    assert sample(metrics, answered) == 1


def test_no_secret_reaches_a_trace_or_a_metric(
    create_user: Callable[..., None],
    fake_binance: FakeBinance,
    collector: TraceCollector,
    run_gateway_process: Callable[[str], AbstractContextManager[tuple[httpx.Client, int]]],
) -> None:
    create_user("justin")
    # Nothing listens there, so what fails on the way to the Simulator is traced as well.
    with run_gateway_process(f"http://127.0.0.1:{free_port()}") as (client, metrics_port):
        sign_in(client)
        session = client.cookies["meridian_session"]
        account_id = client.post("/v1/accounts", json=BINANCE_ACCOUNT).json()["id"]
        account = f"/v1/accounts/{account_id}"
        api_key = client.post(f"{account}/api-keys").json()["secret"]
        bot = {"Authorization": f"Bearer {api_key}"}
        assert client.get(f"{account}/orders", headers=bot).is_success
        # A client cannot put its request into a trace of its choice.
        chosen = {"traceparent": f"00-{'c' * 32}-{'d' * 16}-01"}
        assert client.get("/v1/accounts", headers=chosen).is_success
        # Secrets in places a client can put them by mistake.
        client.get(f"/v1/{api_key}", params={"token": session})
        client.post("/v1/sessions", json={"username": PASSWORD, "password": API_SECRET})

        fake_binance.next_order_answer = (500, b"{}")
        failed = submit(client, account, "60000")
        assert collector.wait_for("send Order", order_id=failed).is_error
        placed = submit(client, account, "60000")
        wait_for_status(client, account, placed, "ACCEPTED")
        assert not collector.wait_for("send Order", order_id=placed).is_error
        collector.wait_for("GET unmatched")
        collector.wait_for("GET /v1/accounts")
        metrics = scrape(metrics_port)

    assert "c" * 32 not in {each.trace_id for each in collector.spans}
    recorded = b"".join(collector.bodies) + metrics.encode()
    assert b"meridian.order_id" in recorded
    secrets = [PASSWORD, session, api_key, API_KEY, API_SECRET, MASTER_KEY.hex(), "signature="]
    assert [secret for secret in secrets if secret.encode() in recorded] == []
