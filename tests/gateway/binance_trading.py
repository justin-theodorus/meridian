"""Runs gateways, one after another, for a trader whose Account is on the Binance testnet."""

import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from meridian.gateway._amounts import format_amount
from meridian.gateway.venue import VenueCredentials, VenueOrderRef

from .conftest import PASSWORD, GatewayDatabaseUrls
from .trader import Trader

type StartGateway = Callable[[], AbstractContextManager[Callable[[], TestClient]]]
type RunGateway = Callable[..., AbstractContextManager[Trader]]


def gateway_runner(
    start_gateway: StartGateway, create_user: Callable[..., None], credentials: VenueCredentials
) -> RunGateway:
    """The trader keeps their Account from one gateway to the next."""
    account_ids: list[str] = []

    @contextmanager
    def run() -> Iterator[Trader]:
        with start_gateway() as new_client:
            client = new_client()
            if not account_ids:
                create_user("justin")
            client.post("/v1/sessions", json={"username": "justin", "password": PASSWORD})
            if not account_ids:
                account_ids.append(create_account(client, credentials))
            yield Trader(client, account_ids[0])

    return run


def create_account(client: TestClient, credentials: VenueCredentials) -> str:
    keys = {"api_key": credentials.api_key, "api_secret": credentials.api_secret}
    created = client.post(
        "/v1/accounts", json={"venue": "binance_testnet", "venue_credentials": keys}
    )
    assert created.status_code == 201, created.text
    account_id: str = created.json()["id"]
    return account_id


def wait_until(condition: Callable[[], bool], what: str, *, seconds: float = 10) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail(f"waited {seconds} s in vain for {what}")
        time.sleep(0.02)


def wait_for(
    trader: Trader,
    ref: VenueOrderRef,
    status: str,
    filled: str | None = None,
    *,
    seconds: float = 10,
) -> dict[str, Any]:
    def has_arrived() -> bool:
        order = trader.order(ref)
        return order["status"] == status and filled in (None, order["filled_quantity"])

    try:
        wait_until(has_arrived, f"{status} {filled or ''}", seconds=seconds)
    except pytest.fail.Exception:
        pytest.fail(f"expected {status} {filled or ''}, got {trader.order(ref)}")
    return trader.order(ref)


def recorded_fills(database: GatewayDatabaseUrls, ref: VenueOrderRef) -> list[dict[str, Any]]:
    with psycopg.connect(database.owner, row_factory=psycopg.rows.dict_row) as connection:
        return connection.execute(
            "SELECT venue_fill_id, price, quantity, fee, fee_asset, is_maker FROM fills "
            "WHERE order_id = %s ORDER BY filled_at, length(venue_fill_id), venue_fill_id",
            (ref.venue_client_order_id,),
        ).fetchall()


def exposure(database: GatewayDatabaseUrls, ref: VenueOrderRef) -> tuple[str, ...]:
    """The position, open buys and open sells of the Account in the Order's symbol."""
    with psycopg.connect(database.owner) as connection:
        row = connection.execute(
            "SELECT position_qty, open_buy_qty, open_sell_qty FROM exposures "
            "JOIN orders USING (account_id, symbol) WHERE orders.id = %s",
            (ref.venue_client_order_id,),
        ).fetchone()
    assert row is not None
    return tuple(format_amount(quantity) for quantity in row)
