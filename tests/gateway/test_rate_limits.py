from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from meridian.gateway import GatewaySettings
from meridian.gateway._rate_limit import SubmitLimiter, SubmitLimitExceededError

from .fake_venue import FakeVenue
from .trader import LIMIT_BUY, MARKET_SELL, Trader

SUBMITS = 3
# Long enough that nothing refills while a test runs.
WINDOW_SECONDS = 3600
SECOND_NS = 1_000_000_000


class FakeClock:
    def __init__(self) -> None:
        self.now_ns = 123_456_789_012_345

    def __call__(self) -> int:
        return self.now_ns

    def advance(self, seconds: float) -> None:
        self.now_ns += round(seconds * SECOND_NS)


@pytest.fixture
def gateway_settings(gateway_settings: GatewaySettings) -> GatewaySettings:
    return replace(gateway_settings, submit_limit=SUBMITS, submit_window_seconds=WINDOW_SECONDS)


def test_submit_over_the_limit_is_refused_with_a_retry_hint(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    for _ in range(SUBMITS):
        trader.place()

    response = trader.submit()

    assert response.status_code == 429
    assert response.json() == {"detail": "Too many submits for this Account; try again later"}
    refill_seconds = WINDOW_SECONDS // SUBMITS
    assert refill_seconds - 60 < int(response.headers["Retry-After"]) <= refill_seconds
    assert len(trader.list()) == SUBMITS
    assert len(fake_venue.submitted) == SUBMITS


def test_account_over_its_limit_does_not_affect_other_accounts(
    trader: Trader, new_trader: Callable[[str], Trader]
) -> None:
    second_id = trader.client.post("/v1/accounts", json={"venue": "simulator"}).json()["id"]
    same_user = Trader(trader.client, second_id)
    other_user = new_trader("someone")
    while trader.submit().status_code != 429:
        pass

    for other in (same_user, other_user):
        assert [other.submit().status_code for _ in range(SUBMITS)] == [201] * SUBMITS


def test_every_caller_of_an_account_shares_its_limit(
    trader: Trader, new_client: Callable[[], TestClient]
) -> None:
    secret = trader.client.post(f"/v1/accounts/{trader.account_id}/api-keys").json()["secret"]
    client = new_client()
    client.headers["Authorization"] = f"Bearer {secret}"
    bot = Trader(client, trader.account_id)
    while bot.submit().status_code != 429:
        pass

    assert trader.submit().status_code == 429


def test_caller_who_may_not_address_an_account_cannot_use_up_its_limit(
    trader: Trader, new_trader: Callable[[str], Trader], new_client: Callable[[], TestClient]
) -> None:
    stranger = new_trader("stranger")
    secret = stranger.client.post(f"/v1/accounts/{stranger.account_id}/api-keys").json()["secret"]
    bot_client = new_client()
    bot_client.headers["Authorization"] = f"Bearer {secret}"

    for client in (stranger.client, bot_client):
        intruder = Trader(client, trader.account_id)
        assert [intruder.submit().status_code for _ in range(SUBMITS + 1)] == [404] * (SUBMITS + 1)

    assert [trader.submit().status_code for _ in range(SUBMITS)] == [201] * SUBMITS


def test_cancels_and_lists_are_not_limited(trader: Trader) -> None:
    ref = trader.place()
    while trader.submit().status_code != 429:
        pass

    assert trader.cancel(ref).status_code == 202
    assert len(trader.list()) == SUBMITS


def test_retry_gets_its_original_answer_and_is_never_limited(trader: Trader) -> None:
    original = trader.submit(key="k")
    for _ in range(SUBMITS):
        assert trader.submit(key="k").content == original.content
    for _ in range(SUBMITS - 1):
        trader.place()
    assert trader.submit().status_code == 429

    retry = trader.submit(key="k")

    assert (retry.status_code, retry.content) == (201, original.content)


def test_refused_submit_leaves_its_key_unused(
    trader: Trader, start_gateway: Callable[[], AbstractContextManager[Callable[[], TestClient]]]
) -> None:
    for _ in range(SUBMITS):
        trader.place()
    assert trader.submit(key="k").status_code == 429

    # Another gateway process starts with an unused limit.
    with start_gateway() as new_client:
        client = new_client()
        client.cookies.update(trader.client.cookies)
        response = Trader(client, trader.account_id).submit(MARKET_SELL, key="k")

    assert response.status_code == 201


def test_orders_rejected_by_a_risk_limit_count_towards_the_limit(trader: Trader) -> None:
    trader.set_limits(max_order_notional="1")
    for _ in range(SUBMITS):
        assert trader.submit().json()["status"] == "REJECTED"

    assert trader.submit().status_code == 429


def test_invalid_order_does_not_count_towards_the_limit(trader: Trader) -> None:
    for _ in range(SUBMITS + 1):
        assert trader.submit({**LIMIT_BUY, "quantity": "0"}).status_code == 422

    assert trader.submit().status_code == 201


@pytest.mark.parametrize(("limit", "window_seconds"), [(1, 1), (3, 10), (100, 10), (7, 3600)])
def test_whole_limit_can_be_used_at_once(limit: int, window_seconds: int) -> None:
    limiter = SubmitLimiter(limit, window_seconds, FakeClock())
    account_id = uuid4()

    for _ in range(limit):
        limiter.count(account_id)

    with pytest.raises(SubmitLimitExceededError):
        limiter.count(account_id)


def test_submit_is_accepted_again_after_the_hinted_wait() -> None:
    clock = FakeClock()
    limiter = SubmitLimiter(4, 10, clock)
    account_id = uuid4()
    for _ in range(4):
        limiter.count(account_id)
    with pytest.raises(SubmitLimitExceededError) as refusal:
        limiter.count(account_id)
    assert refusal.value.retry_after_seconds == 3

    clock.advance(2.4)
    with pytest.raises(SubmitLimitExceededError) as refusal:
        limiter.count(account_id)
    assert refusal.value.retry_after_seconds == 1

    clock.advance(refusal.value.retry_after_seconds)
    limiter.count(account_id)


def test_idle_account_saves_up_no_more_than_the_limit() -> None:
    clock = FakeClock()
    limiter = SubmitLimiter(2, 10, clock)
    account_id = uuid4()
    limiter.count(account_id)

    clock.advance(3600)

    limiter.count(account_id)
    limiter.count(account_id)
    with pytest.raises(SubmitLimitExceededError):
        limiter.count(account_id)
