"""The load test's Accounts, traffic and probes against a real gateway."""

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from meridian.gateway import GatewaySettings
from meridian.loadtest._accounts import AccountsFileError, load_accounts, provision, save_accounts
from meridian.loadtest._guards import Prober
from meridian.loadtest._traffic import Bots, Clock, Instruction, Submit, failures

from .conftest import PASSWORD
from .live_bot import listening
from .trader import Trader

LIMIT = 20


@pytest.fixture
def gateway_settings(gateway_settings: GatewaySettings) -> GatewaySettings:
    return replace(gateway_settings, submit_limit=LIMIT, submit_window_seconds=3600)


@pytest.fixture
def gateway_url(trader: Trader) -> Iterator[str]:
    """Of a gateway where the User justin has one Account already."""
    with listening(trader.client) as url:
        yield url


def owned(trader: Trader) -> set[UUID]:
    return {UUID(each["id"]) for each in trader.client.get("/v1/accounts").json()}


def test_provisioning_again_adds_only_what_is_missing(
    trader: Trader, gateway_url: str, tmp_path: Path
) -> None:
    path = tmp_path / "accounts.json"

    first = asyncio.run(provision(gateway_url, "justin", PASSWORD, 2, path))
    assert len(first) == 3
    assert UUID(trader.account_id) in {account.id for account in first}
    assert asyncio.run(provision(gateway_url, "justin", PASSWORD, 2, path)) == first
    more = asyncio.run(provision(gateway_url, "justin", PASSWORD, 4, path))

    assert more[:3] == first
    assert load_accounts(path) == more
    assert owned(trader) == {account.id for account in more}
    assert len(more) == 5


def test_an_account_whose_key_was_lost_gets_a_new_one(
    trader: Trader, gateway_url: str, tmp_path: Path
) -> None:
    path = tmp_path / "accounts.json"
    first = asyncio.run(provision(gateway_url, "justin", PASSWORD, 2, path))
    save_accounts(path, first[:1])

    again = asyncio.run(provision(gateway_url, "justin", PASSWORD, 2, path))

    assert {account.id for account in again} == {account.id for account in first}
    assert owned(trader) == {account.id for account in first}


def test_a_file_from_another_stack_is_not_overwritten(
    gateway_url: str, signed_in: Callable[[str], TestClient], tmp_path: Path
) -> None:
    path = tmp_path / "accounts.json"
    asyncio.run(provision(gateway_url, "justin", PASSWORD, 1, path))
    before = path.read_bytes()
    signed_in("someone")

    with pytest.raises(AccountsFileError, match="another stack"):
        asyncio.run(provision(gateway_url, "someone", PASSWORD, 1, path))
    with pytest.raises(AccountsFileError, match="password"):
        asyncio.run(provision(gateway_url, "someone", "not the password", 1, path))
    assert path.read_bytes() == before


def test_bots_trade_and_cannot_reach_each_other(
    trader: Trader, gateway_url: str, tmp_path: Path
) -> None:
    path = tmp_path / "accounts.json"
    accounts = asyncio.run(provision(gateway_url, "justin", PASSWORD, 1, path))

    async def trade() -> tuple[list[Submit], Prober]:
        clock = Clock()
        async with Bots(gateway_url, accounts, Instruction("BTCUSDT", "0.00001"), clock) as bots:
            submits = await bots.submit_on_schedule(range(2), 50, clock.now(), 0.2, "load")
            runaway = await bots.submit_on_schedule(range(1), 100, clock.now(), LIMIT / 100, "run")
            prober = Prober(bots, "probe")
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(prober.run(), 0.9)
            return [*submits, *runaway], prober

    submits, prober = asyncio.run(trade())

    assert len(submits) == 10 + LIMIT
    assert failures(submits) == {"HTTP 429": 5}
    assert prober.problems() == []
    assert prober.result().refused == 4
    for account in accounts:
        orders = Trader(trader.client, str(account.id)).list()
        told = {each.order_id for each in submits if each.account_id == account.id} - {None}
        assert {UUID(order["id"]) for order in orders} == told
        assert {order["side"] for order in orders} == {"BUY", "SELL"}
