"""`WS /v1/market`, and the Mids that risk checks take from the ticks on the bus."""

import asyncio
import os
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from message_bus import mock_bus
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect
from tick_bus import send, tick

from meridian.bus import TickTrade
from meridian.gateway import GatewaySettings, _market, _ticks
from meridian.gateway._ticks import FellBehindError, TickFeed, TickSubscription
from meridian.gateway.marks import MarkSource
from meridian.gateway.venue import Symbol

from .account_stream import AccountStream, following, watching
from .binance_trading import wait_until
from .conftest import RunGateway
from .fake_venue import FakeVenue
from .live_simulator import live_simulator
from .test_risk_limits import before_today, is_rejected, limit_order, start_of_trading_day, trade
from .trader import Trader

REAL_BUS = os.environ.get("MERIDIAN_TEST_BUS")


@pytest.fixture(autouse=True)
def _reconnect_quickly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_ticks, "RETRY_SECONDS", 0.05)


@pytest.fixture
def tick_bus() -> Iterator[str]:
    """Each test needs a topic of its own, so none may share a bus."""
    with mock_bus() as address:
        send(address, b"creates the topic, so that a gateway need not wait for it")
        yield address


@pytest.fixture
def gateway_settings(gateway_settings: GatewaySettings, tick_bus: str) -> GatewaySettings:
    return replace(gateway_settings, kafka_bootstrap_servers=tick_bus)


@pytest.fixture
def mark_source() -> MarkSource | None:
    return None


def now() -> datetime:
    return datetime.now(UTC)


def public_trade(price: str) -> TickTrade:
    return TickTrade.model_validate(
        {"side": "SELL", "price": price, "quantity": "0.50", "traded_at": "2026-01-02T03:04:05Z"}
    )


def wait_until_followed(tick_bus: str, market: AccountStream) -> None:
    """Return once the gateway relays every tick sent from now on."""
    send(tick_bus, tick("BTCUSDT", "1", "3", published_at=now()))
    while market.next()["mid"] != "2":
        pass


def new_api_key(trader: Trader) -> tuple[str, dict[str, str]]:
    created = trader.client.post(f"/v1/accounts/{trader.account_id}/api-keys").json()
    return created["id"], {"Authorization": f"Bearer {created['secret']}"}


# What arrives.


def test_subscribed_symbols_get_top_of_book_mid_and_trades(tick_bus: str, trader: Trader) -> None:
    with watching(trader.client, {}, "BTCUSDT") as market:
        wait_until_followed(tick_bus, market)
        send(
            tick_bus,
            tick("ETHUSDT", "10", "11", published_at=now()),
            tick("BTCUSDT", "100", "101.5", public_trade("100.10"), published_at=now()),
        )
        message = market.next()

    assert message.pop("published_at")
    assert message == {
        "type": "tick",
        "symbol": "BTCUSDT",
        "bid": {"price": "100", "quantity": "1"},
        "ask": {"price": "101.5", "quantity": "2"},
        "mid": "100.75",
        "trades": [
            {
                "side": "SELL",
                "price": "100.1",
                "quantity": "0.5",
                "traded_at": "2026-01-02T03:04:05Z",
            }
        ],
    }


def test_new_stream_starts_with_the_book_as_it_is_and_no_old_trades(
    tick_bus: str, run_gateway: RunGateway
) -> None:
    send(
        tick_bus,
        tick("BTCUSDT", "100", "101", public_trade("100"), published_at=now()),
        tick("ETHUSDT", "10", "11", published_at=now()),
    )

    def first_messages(client: TestClient) -> list[dict[str, Any]]:
        with watching(client) as market:
            return [market.next(), market.next()]

    with run_gateway() as [trader]:
        early = first_messages(trader.client)
        late = first_messages(trader.client)

    for messages in (early, late):
        assert {each["symbol"]: each["mid"] for each in messages} == {
            "BTCUSDT": "100.5",
            "ETHUSDT": "10.5",
        }
    assert [each["trades"] for each in late] == [[], []]


def test_messages_that_are_not_ticks_are_skipped(tick_bus: str, trader: Trader) -> None:
    with watching(trader.client) as market:
        wait_until_followed(tick_bus, market)
        send(
            tick_bus,
            b"nonsense",
            tick("SOLUSDT", "1", "2", published_at=now()),
            tick("BTCUSDT", "100", "101", published_at=now()),
        )
        assert market.next()["mid"] == "100.5"


def test_live_simulator_supplies_the_market_and_the_mid(
    tmp_path: Path, tick_bus: str, trader: Trader, fake_venue: FakeVenue
) -> None:
    trade(trader, fake_venue, "BUY", "10", "110", filled_at=now())

    with live_simulator(tmp_path / "tape", tick_bus) as simulator, simulator.running():
        with watching(trader.client, {}, "BTCUSDT") as market:
            while (message := market.next())["mid"] is None:
                pass
        with following(trader) as stream:
            positions = stream.until("positions")[-1]

    assert (message["bid"]["price"], message["ask"]["price"]) == ("100", "101")
    assert positions["positions"][0]["valuation_price"] == "100.5"
    assert positions["daily_pnl"] == "-95"
    trader.set_limits(daily_loss_limit="95")
    assert is_rejected(trader, limit_order("BUY", "1"))


# Mids.


def test_daily_loss_follows_the_live_mid(
    tick_bus: str, trader: Trader, fake_venue: FakeVenue
) -> None:
    trader.set_limits(daily_loss_limit="50")
    trade(trader, fake_venue, "BUY", "10", "100", filled_at=now())

    with watching(trader.client, {}, "BTCUSDT") as market:
        wait_until_followed(tick_bus, market)
        send(tick_bus, tick("BTCUSDT", "95", "95.02", published_at=now()))
        market.next()
        assert not is_rejected(trader, limit_order("BUY", "1"))
        send(tick_bus, tick("BTCUSDT", "94.99", "95.01", published_at=now()))
        market.next()
        assert is_rejected(trader, limit_order("BUY", "1"))


def assert_restarted_gateway_loses(
    loss: str, run_gateway: RunGateway, fake_venue: FakeVenue
) -> None:
    """Hold 10 bought before today at 100, restart the gateway, and compare the Daily loss."""
    with run_gateway() as [trader]:
        trade(trader, fake_venue, "BUY", "10", "100", filled_at=before_today())
    with run_gateway() as [trader]:
        with watching(trader.client, {}, "BTCUSDT") as market:
            market.next()
        with following(trader) as stream:
            assert stream.until("positions")[-1]["daily_pnl"] == f"-{loss}"
        trader.set_limits(daily_loss_limit=loss)
        assert is_rejected(trader, limit_order("BUY", "1"))


def test_restarted_gateway_finds_the_mid_at_midnight_on_the_bus(
    tick_bus: str, run_gateway: RunGateway, fake_venue: FakeVenue
) -> None:
    today = start_of_trading_day()
    send(
        tick_bus,
        tick("BTCUSDT", "69", "71", published_at=today - timedelta(hours=1)),
        tick("BTCUSDT", "79", "81", published_at=before_today()),
        tick("BTCUSDT", "89", "91", published_at=today),
        tick("BTCUSDT", "74", "76", published_at=now()),
    )

    assert_restarted_gateway_loses("50", run_gateway, fake_venue)


def test_first_order_after_a_restart_is_checked_at_the_mid(
    tick_bus: str, run_gateway: RunGateway, fake_venue: FakeVenue
) -> None:
    with run_gateway() as [trader]:
        trade(trader, fake_venue, "BUY", "10", "100", filled_at=now())
        trader.set_limits(daily_loss_limit="50")
    send(tick_bus, tick("BTCUSDT", "49", "51", published_at=now()))

    with run_gateway() as [trader]:
        assert is_rejected(trader, limit_order("BUY", "1"))


@pytest.mark.skipif(REAL_BUS is None, reason="the mock broker cannot look offsets up by time")
@pytest.mark.parametrize("tick_bus", [REAL_BUS])
def test_restarted_gateway_need_not_read_the_whole_day(
    tick_bus: str,
    run_gateway: RunGateway,
    fake_venue: FakeVenue,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runs once per bus: it needs the only ticks there, in the order of their times."""
    monkeypatch.setattr(_ticks, "LOOK_BACK", 1)
    today = start_of_trading_day()
    send(
        tick_bus,
        tick("BTCUSDT", "69", "71", published_at=today - timedelta(hours=1)),
        tick("BTCUSDT", "79", "81", published_at=before_today()),
        tick("BTCUSDT", "89", "91", published_at=today),
        tick("BTCUSDT", "59", "61", published_at=today + timedelta(milliseconds=1)),
        tick("BTCUSDT", "74", "76", published_at=now()),
    )

    assert_restarted_gateway_loses("50", run_gateway, fake_venue)


def test_mid_at_midnight_is_the_last_one_before_it() -> None:
    async def scenario() -> None:
        feed = TickFeed("unused")
        btc = Symbol.BTCUSDT
        today = start_of_trading_day()
        day = (today + timedelta(hours=8)).date()

        def receive(mid: int, published_at: datetime) -> None:
            sent = tick("BTCUSDT", str(mid - 1), str(mid + 1), published_at=published_at)
            feed._relay(sent)

        assert (feed.mid(btc), feed.opening_mid(btc, day)) == (None, None)
        receive(80, today - timedelta(seconds=1))
        assert (feed.mid(btc), feed.opening_mid(btc, day)) == (Decimal(80), Decimal(80))
        receive(90, today)
        receive(95, today + timedelta(hours=1))
        assert (feed.mid(btc), feed.opening_mid(btc, day)) == (Decimal(95), Decimal(80))
        receive(70, today + timedelta(days=2))
        assert feed.opening_mid(btc, day + timedelta(days=2)) == 95
        assert feed.opening_mid(Symbol.ETHUSDT, day) is None

    asyncio.run(scenario())


# Who may watch, and how much.


def test_market_is_refused_without_valid_credentials(
    trader: Trader, new_client: Callable[[], TestClient]
) -> None:
    def refusal(client: TestClient, headers: dict[str, str], *symbols: str) -> int:
        with (
            pytest.raises(WebSocketDenialResponse) as refused,
            watching(client, headers, *symbols),
        ):
            pass
        return int(refused.value.status_code)

    assert refusal(new_client(), {}) == 401
    assert refusal(trader.client, {"Authorization": "Bearer wrong"}) == 401
    assert refusal(trader.client, {"Origin": "https://evil.test"}) == 403


def test_unknown_symbol_is_refused(trader: Trader) -> None:
    with (
        pytest.raises((WebSocketDisconnect, WebSocketDenialResponse)),
        watching(trader.client, {}, "DOGEUSDT"),
    ):
        pass


def test_api_key_watches_until_it_is_revoked(
    tick_bus: str,
    trader: Trader,
    new_client: Callable[[], TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_market, "REAUTHENTICATE_SECONDS", 0.1)
    key_id, headers = new_api_key(trader)

    with watching(new_client(), headers) as market:
        send(tick_bus, tick("BTCUSDT", "100", "101", published_at=now()))
        assert market.next()["mid"] == "100.5"
        trader.client.delete(f"/v1/accounts/{trader.account_id}/api-keys/{key_id}")
        with pytest.raises(WebSocketDisconnect) as closed:
            market.next()

    assert closed.value.code == 1008


def test_user_has_a_limited_number_of_market_streams(
    new_trader: Callable[[str], Trader], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_market, "MAX_MARKET_STREAMS", 1)
    alice, bob = new_trader("alice"), new_trader("bob")

    with watching(alice.client):
        with pytest.raises(WebSocketDenialResponse) as refused, watching(alice.client):
            pass
        with watching(bob.client):
            pass

    assert refused.value.status_code == 429

    def is_free_again() -> bool:
        try:
            with watching(alice.client):
                return True
        except WebSocketDenialResponse:
            return False

    wait_until(is_free_again, "the closed stream to stop counting")


def test_subscriber_that_falls_behind_is_told_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_ticks, "MAX_WAITING_TICKS", 1)

    async def scenario() -> None:
        subscription = TickSubscription([Symbol.BTCUSDT])
        sent = tick("BTCUSDT", "100", "101", published_at=now())
        subscription.offer(Symbol.BTCUSDT, sent)
        assert await subscription.next() == sent
        for _ in range(2):
            subscription.offer(Symbol.BTCUSDT, sent)
        with pytest.raises(FellBehindError):
            await subscription.next()

    asyncio.run(scenario())


class TestWithoutABus:
    @pytest.fixture
    def tick_bus(self) -> str | None:
        return None

    def test_market_is_refused(self, trader: Trader) -> None:
        with pytest.raises(WebSocketDenialResponse) as refused, watching(trader.client):
            pass

        assert refused.value.status_code == 503


class TestWhileTheBusIsAway:
    @pytest.fixture
    def tick_bus(self, monkeypatch: pytest.MonkeyPatch) -> str:
        monkeypatch.setattr(_ticks, "_REQUEST_SECONDS", 0.2)
        monkeypatch.setattr(_ticks, "START_SECONDS", 0.2)
        return "127.0.0.1:1"

    def test_orders_are_checked_at_the_last_fill_price(
        self, trader: Trader, fake_venue: FakeVenue
    ) -> None:
        trader.set_limits(daily_loss_limit="50")
        trade(trader, fake_venue, "BUY", "10", "100")
        assert not is_rejected(trader, limit_order("BUY", "1"))
        trade(trader, fake_venue, "BUY", "1", "90")

        assert is_rejected(trader, limit_order("BUY", "1"))
