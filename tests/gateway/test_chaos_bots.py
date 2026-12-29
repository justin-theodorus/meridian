"""The Bots of the chaos harness against a real gateway whose connections are cut."""

import asyncio
from collections.abc import Iterator
from uuid import UUID

import pytest

from meridian.bot import gateway as bot_gateway
from meridian.chaos._bots import Bots, ChaosAccount, Pace

from .live_bot import Cut, Network, idempotency_keys, listening, new_api_key
from .trader import Trader

QUANTITY = 1_000_000
PACE = Pace("BTCUSDT", QUANTITY, bots_per_account=2, orders_per_second=50)


@pytest.fixture(autouse=True)
def _retry_quickly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bot_gateway, "_INITIAL_BACKOFF_SECONDS", 0.01)
    monkeypatch.setattr(bot_gateway, "_MAX_BACKOFF_SECONDS", 0.05)


@pytest.fixture
def network(trader: Trader) -> Iterator[Network]:
    with listening(trader.client) as url:
        network = Network(url)
        with network.running():
            yield network


def test_every_submit_becomes_one_order_though_answers_are_lost(
    trader: Trader, network: Network
) -> None:
    account = ChaosAccount(UUID(str(trader.account_id)), new_api_key(trader))
    bots = Bots(network.url, [account], PACE)

    async def trade() -> None:
        network.submit_cuts += [Cut.BEFORE_THE_ANSWER, Cut.BEFORE_THE_GATEWAY] * 3
        async with bots.running():
            async with bots.mid_order():
                while bots.answered < 10:
                    bots.raise_failure()
                    await asyncio.sleep(0.01)
            await bots.stop()

    asyncio.run(asyncio.wait_for(trade(), 30))

    assert all(submit.is_answered and submit.order_id for submit in bots.submits)
    assert len(idempotency_keys(network.submits)) > len(bots.submits)
    orders = {UUID(order["id"]) for order in trader.list()}
    assert orders == {submit.order_id for submit in bots.submits}
    assert len(orders) == len(bots.submits)
