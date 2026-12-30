"""`WS /v1/stream`: one Account's Orders, fills, positions and P&L."""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect
from web_server import serving
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from meridian.gateway import GatewaySettings, _stream, create_app
from meridian.gateway._account_changes import AccountChanges
from meridian.gateway.cli import main
from meridian.gateway.venue import Venue

from .account_stream import events, following, streaming
from .conftest import GatewayDatabaseUrls, RunGateway
from .fake_binance import BINANCE_ACCOUNT, FakeBinance
from .fake_marks import FakeMarks
from .fake_venue import FakeVenue
from .trader import LIMIT_BUY, Trader


def new_api_key(trader: Trader) -> tuple[str, dict[str, str]]:
    """The key's ID and the headers that present it."""
    created = trader.client.post(f"/v1/accounts/{trader.account_id}/api-keys").json()
    return created["id"], {"Authorization": f"Bearer {created['secret']}"}


# What arrives, and in which order.


def test_new_stream_starts_with_open_orders_recent_fills_and_positions(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    canceled = trader.place()
    fake_venue.confirm_cancel(canceled)
    resting = trader.place()
    fill_id = fake_venue.fill(resting, "0.5")

    with following(trader) as stream:
        snapshot, positions = stream.next(), stream.next()

    assert snapshot["type"] == "snapshot"
    assert snapshot["orders"] == [trader.order(resting)]
    [fill] = snapshot["fills"]
    assert (fill["venue_fill_id"], fill["order_id"]) == (fill_id, resting.venue_client_order_id)
    assert (fill["quantity"], fill["price"]) == ("0.5", "60000")
    assert positions == {
        "type": "positions",
        "positions": [
            {
                "symbol": "BTCUSDT",
                "quantity": "0.5",
                "average_cost": "60000",
                "open_buy_quantity": "1",
                "open_sell_quantity": "0",
                "valuation_price": "60000",
                "realized_pnl_today": "0",
                "unrealized_pnl": "0",
            }
        ],
        "realized_pnl_today": "0",
        "unrealized_pnl": "0",
        "daily_pnl": "0",
    }


def test_fills_say_whether_the_order_was_the_maker(trader: Trader, fake_venue: FakeVenue) -> None:
    ref = trader.place()
    for is_maker in (False, True, None):
        fake_venue.fill(ref, "0.5", is_maker=is_maker)

    with following(trader) as stream:
        snapshot = stream.next()
    with following(trader, after="0") as stream:
        replayed = [stream.until("fill")[-1]["fill"] for _ in range(3)]

    assert [fill["is_maker"] for fill in snapshot["fills"]] == [False, True, None]
    assert replayed == snapshot["fills"]


def test_fills_from_before_the_maker_flag_survive_the_upgrade(
    run_gateway: RunGateway,
    fake_venue: FakeVenue,
    database: GatewayDatabaseUrls,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with run_gateway() as [trader]:
        ref = trader.place()
        fake_venue.fill(ref, "0.5")
    with psycopg.connect(database.owner) as connection:  # Back to what the release before it left.
        connection.execute("ALTER TABLE fills DROP COLUMN is_maker")
        connection.execute("DROP TABLE venue_cursors")
        connection.execute("UPDATE alembic_version SET version_num = '0014'")
        connection.execute("UPDATE outbox SET payload = (payload::jsonb - 'is_maker')::text")
    monkeypatch.setenv("MERIDIAN_GATEWAY_OWNER_DATABASE_URL", database.owner)

    assert main(["migrate"]) == 0

    with run_gateway() as [trader]:
        fake_venue.fill(ref, "1", is_maker=True)
        with following(trader) as stream:
            fills = stream.next()["fills"]
        with following(trader, after="0") as stream:
            replayed = [stream.until("fill")[-1]["fill"] for _ in range(2)]
    assert [(fill["quantity"], fill["is_maker"]) for fill in fills] == [("0.5", None), ("1", True)]
    assert replayed == fills


def test_order_changes_and_fills_arrive_in_the_order_they_happened(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    with following(trader) as stream:
        stream.until("positions")
        ref = trader.place()
        fake_venue.fill(ref, "0.5")
        fake_venue.fill(ref, "1")
        messages = stream.until_order("FILLED") + stream.until("fill")

    assert events(messages) == [
        ("order", "PENDING_SEND"),
        ("order", "ACCEPTED"),
        ("order", "PARTIALLY_FILLED"),
        ("fill", "0.5"),
        ("order", "FILLED"),
        ("fill", "1"),
    ]
    assert [each for each in messages if each["type"] == "order"][-1]["order"] == trader.order(ref)
    cursors = [int(each["cursor"]) for each in messages if "cursor" in each]
    assert cursors == sorted(set(cursors))


def test_positions_follow_the_fill_that_changed_them(trader: Trader, fake_venue: FakeVenue) -> None:
    buy = trader.place()
    fake_venue.fill(buy, "1.5")
    sell = trader.place({**LIMIT_BUY, "side": "SELL", "price": "61000", "quantity": "1"})

    with following(trader) as stream:
        stream.until("positions")
        fake_venue.fill(sell, "1", price="61000")
        stream.until("fill")
        after = stream.next()

    [position] = after["positions"]
    assert (position["quantity"], position["open_sell_quantity"]) == ("0.5", "0")
    # The last fill price stands in for the Mid.
    assert position["valuation_price"] == "61000"
    assert (after["realized_pnl_today"], after["unrealized_pnl"]) == ("1000", "500")


def test_pnl_changes_with_the_mid_without_any_order(
    trader: Trader, fake_venue: FakeVenue, fake_marks: FakeMarks
) -> None:
    fake_venue.fill(trader.place(), "1.5")

    with following(trader) as stream:
        stream.until("positions")
        fake_marks.set("BTCUSDT", "59000")
        update = stream.next()

    assert update["type"] == "positions"
    assert update["unrealized_pnl"] == "-1500"


def test_daily_pnl_counts_a_position_held_overnight_from_the_mid_at_midnight(
    trader: Trader, fake_venue: FakeVenue, fake_marks: FakeMarks
) -> None:
    fake_venue.fill(trader.place(), "1.5", filled_at=datetime.now(UTC) - timedelta(days=2))
    fake_marks.set_opening("BTCUSDT", "59000")
    fake_marks.set("BTCUSDT", "59100")

    with following(trader) as stream:
        positions = stream.until("positions")[-1]

    assert (positions["unrealized_pnl"], positions["daily_pnl"]) == ("-1350", "150")


def test_average_cost_is_rounded_to_the_smallest_amount(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    ref = trader.place()
    fake_venue.fill(ref, "1", price="60000")
    fake_venue.fill(ref, "0.5", price="60000.01")

    with following(trader) as stream:
        positions = stream.until("positions")[-1]

    assert positions["positions"][0]["average_cost"] == "60000.00333333"


def test_pnl_realized_on_an_earlier_trading_day_is_not_counted(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    earlier = datetime.now(UTC) - timedelta(days=2)
    fake_venue.fill(trader.place(), "1.5", filled_at=earlier)
    sell = trader.place({**LIMIT_BUY, "side": "SELL", "price": "61000"})
    fake_venue.fill(sell, "1.5", price="61000", filled_at=earlier)

    with following(trader) as stream:
        positions = stream.until("positions")[-1]

    assert positions["realized_pnl_today"] == "0"
    assert positions["positions"][0]["average_cost"] is None


def test_binance_account_streams_past_events_that_are_not_shown(
    signed_in: Callable[[str], TestClient], fake_binance: FakeBinance
) -> None:
    client = signed_in("justin")
    account_id = client.post("/v1/accounts", json=BINANCE_ACCOUNT).json()["id"]

    with streaming(client, account_id=account_id) as stream:
        snapshot, positions = stream.next(), stream.next()
    # Its only event so far is the opening Venue grant.
    with streaming(client, account_id=account_id, after=snapshot["cursor"]) as stream:
        resumed = stream.next()

    assert snapshot["orders"] == snapshot["fills"] == positions["positions"] == []
    assert resumed == positions


# Resuming.


def test_resumed_stream_replays_what_was_missed_exactly_once(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    with following(trader) as stream:
        stream.until("positions")
        ref = trader.place()
        cursor = stream.until_order("ACCEPTED")[-1]["cursor"]
    fake_venue.fill(ref, "0.5")
    fake_venue.fill(ref, "1")

    with following(trader, after=cursor) as stream:
        messages = stream.until("positions")

    assert events(messages) == [
        ("order", "PARTIALLY_FILLED"),
        ("fill", "0.5"),
        ("order", "FILLED"),
        ("fill", "1"),
    ]
    assert messages[-1]["positions"][0]["quantity"] == "1.5"


def test_stream_resumes_across_a_gateway_restart(
    run_gateway: RunGateway, fake_venue: FakeVenue
) -> None:
    with run_gateway() as [trader], following(trader) as stream:
        cursor = stream.next()["cursor"]
        ref = trader.place()
        cursor = stream.until_order("ACCEPTED")[-1]["cursor"]
    fake_venue.fill(ref, "1.5")

    with run_gateway() as [trader], following(trader, after=cursor) as stream:
        messages = stream.until("fill")

    assert events(messages) == [("order", "FILLED"), ("fill", "1.5")]


def test_long_replay_shows_positions_only_once_it_has_caught_up(
    trader: Trader, fake_venue: FakeVenue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_stream, "BATCH_SIZE", 2)
    ref = trader.place()
    with following(trader) as stream:
        cursor = stream.next()["cursor"]
    for _ in range(3):
        fake_venue.fill(ref, "0.5")

    with following(trader, after=cursor) as stream:
        messages = stream.until("positions")

    assert [kind for kind, _ in events(messages)] == ["order", "fill"] * 3
    assert messages[-1]["positions"][0]["quantity"] == "1.5"


@pytest.mark.parametrize("cursor", ["999999999", "nonsense", "٣", "9" * 40])
def test_cursor_that_cannot_be_resumed_from_gets_a_snapshot(trader: Trader, cursor: str) -> None:
    trader.place()

    with following(trader, after=cursor) as stream:
        snapshot = stream.next()

    assert snapshot["type"] == "snapshot"
    assert len(snapshot["orders"]) == 1


def test_account_that_had_no_events_yet_resumes_without_missing_any(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    with following(trader) as stream:
        cursor = stream.next()["cursor"]
    fake_venue.confirm_cancel(trader.place(), reason="too late")

    with following(trader, after=cursor) as stream:
        messages = stream.until("positions")

    assert [status for _, status in events(messages)] == ["PENDING_SEND", "ACCEPTED", "CANCELED"]


def test_event_whose_wake_up_was_lost_still_arrives(
    trader: Trader, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_stream, "REAUTHENTICATE_SECONDS", 0.1)
    monkeypatch.setattr(AccountChanges, "announce", lambda *_: None)

    with following(trader) as stream:
        stream.until("positions")
        trader.place()
        stream.until_order("ACCEPTED")


# Who may read it, and how much.


def test_account_has_a_limited_number_of_streams(
    new_trader: Callable[[str], Trader], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_stream, "MAX_STREAMS_PER_ACCOUNT", 1)
    alice, bob = new_trader("alice"), new_trader("bob")

    with following(alice) as stream:
        stream.next()
        with pytest.raises(WebSocketDenialResponse) as refused, following(alice):
            pass
        with following(bob) as bobs:
            bobs.next()
    with following(alice) as stream:
        stream.next()

    assert refused.value.status_code == 429


def test_stream_carries_only_its_own_accounts_events(
    new_trader: Callable[[str], Trader], fake_venue: FakeVenue
) -> None:
    alice, bob = new_trader("alice"), new_trader("bob")
    with following(alice) as alices, following(bob) as bobs:
        alices.until("positions")
        bobs.until("positions")
        fake_venue.fill(alice.place(), "1.5")
        bobs_order = bob.place()
        fake_venue.fill(bobs_order, "0.5")
        messages = bobs.until("fill")
        messages.append(bobs.until("positions")[-1])
        alices_messages = alices.until("fill")

    assert {each["order"]["id"] for each in messages if "order" in each} == {
        bobs_order.venue_client_order_id
    }
    assert messages[-1]["positions"][0]["quantity"] == "0.5"
    assert events(alices_messages)[-1] == ("fill", "1.5")


def test_another_accounts_cursor_reveals_nothing_of_it(
    new_trader: Callable[[str], Trader],
) -> None:
    alice, bob = new_trader("alice"), new_trader("bob")
    alice.place()
    with following(alice) as stream:
        alices_cursor = stream.next()["cursor"]

    with following(bob, after=alices_cursor) as stream:
        snapshot = stream.next()

    assert (snapshot["type"], snapshot["orders"], snapshot["cursor"]) == ("snapshot", [], "0")


def test_api_key_streams_its_own_account_without_naming_it(
    trader: Trader, new_client: Callable[[], TestClient]
) -> None:
    _, headers = new_api_key(trader)
    trader.place()

    with streaming(new_client(), headers) as stream:
        assert len(stream.next()["orders"]) == 1


def test_stream_is_refused_without_access_to_the_account(
    new_trader: Callable[[str], Trader], new_client: Callable[[], TestClient]
) -> None:
    alice, bob = new_trader("alice"), new_trader("bob")
    _, bobs_key = new_api_key(bob)

    def refusal(client: TestClient, headers: dict[str, str] | None = None, /, **params: str) -> int:
        with (
            pytest.raises(WebSocketDenialResponse) as refused,
            streaming(client, headers, **params),
        ):
            pass
        return int(refused.value.status_code)

    alices = {"account_id": alice.account_id}
    assert refusal(new_client(), **alices) == 401
    assert refusal(bob.client, **alices) == 404
    assert refusal(bob.client, account_id=str(uuid4())) == 404
    assert refusal(new_client(), bobs_key, **alices) == 404
    # A bad API key is not made good by a valid session next to it.
    assert refusal(alice.client, {"Authorization": "Bearer wrong"}, **alices) == 401
    assert refusal(alice.client, {"Authorization": "Basic wrong"}, **alices) == 401
    assert refusal(alice.client) == 422


def test_session_is_refused_from_another_origin(trader: Trader) -> None:
    def connect_from(origin: str) -> None:
        with streaming(trader.client, {"Origin": origin}, account_id=trader.account_id) as stream:
            stream.next()

    connect_from("https://gateway.test")
    for origin in ("https://evil.test", "https://sub.gateway.test", "null"):
        with pytest.raises(WebSocketDenialResponse) as refused:
            connect_from(origin)
        assert refused.value.status_code == 403


def test_stream_closes_once_its_api_key_is_revoked(
    trader: Trader, new_client: Callable[[], TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_stream, "REAUTHENTICATE_SECONDS", 0.1)
    key_id, headers = new_api_key(trader)

    with streaming(new_client(), headers) as stream:
        stream.until("positions")
        trader.client.delete(f"/v1/accounts/{trader.account_id}/api-keys/{key_id}")
        with pytest.raises(WebSocketDisconnect) as closed:
            stream.next()

    assert closed.value.code == 1008


def test_stream_closes_once_its_session_is_signed_out(
    trader: Trader, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_stream, "REAUTHENTICATE_SECONDS", 0.1)

    with following(trader) as stream:
        stream.until("positions")
        trader.client.delete("/v1/sessions")
        with pytest.raises(WebSocketDisconnect) as closed:
            stream.next()

    assert closed.value.code == 1008


def test_database_role_reads_only_the_scoped_accounts_events(
    new_trader: Callable[[str], Trader], database: GatewayDatabaseUrls
) -> None:
    alice, bob = new_trader("alice"), new_trader("bob")
    alice.place()
    bob.place()

    with psycopg.connect(database.app) as connection:
        unscoped = connection.execute("SELECT account_id FROM outbox").fetchall()
        connection.execute("SELECT set_config('meridian.account_id', %s, true)", (bob.account_id,))
        scoped = connection.execute("SELECT DISTINCT account_id::text FROM outbox").fetchall()

    assert unscoped == []
    assert scoped == [(bob.account_id,)]


def test_lost_database_closes_the_stream_so_that_the_client_resumes(
    trader: Trader, database: GatewayDatabaseUrls, monkeypatch: pytest.MonkeyPatch
) -> None:
    with following(trader) as stream:
        stream.until("positions")

        def fail(*_: object, **__: object) -> None:
            raise psycopg.OperationalError("the connection is lost")

        monkeypatch.setattr(_stream, "_read_batch", fail)
        trader.submit()
        with pytest.raises(WebSocketDisconnect) as closed:
            stream.next()

    assert closed.value.code == 1013


def test_api_key_streams_over_a_real_connection(
    run_gateway: RunGateway,
    gateway_settings: GatewaySettings,
    fake_venue: FakeVenue,
) -> None:
    with run_gateway() as [trader]:
        _, headers = new_api_key(trader)
        orders_url = trader.orders_url
    settings = replace(gateway_settings, is_cookie_secure=False)

    with serving(create_app(settings, {Venue.SIMULATOR: fake_venue})) as url:
        stream_url = f"{url.replace('http', 'ws', 1)}/v1/stream"
        with connect(stream_url, additional_headers=headers) as stream:
            assert '"snapshot"' in stream.recv(timeout=10)
            assert '"positions"' in stream.recv(timeout=10)
            submitted = httpx.post(
                f"{url}{orders_url}",
                json=LIMIT_BUY,
                headers={**headers, "Idempotency-Key": "one"},
            )
            assert submitted.status_code == 201
            assert submitted.json()["id"] in stream.recv(timeout=10)
        with pytest.raises(InvalidStatus) as refused:
            connect(stream_url)

    assert refused.value.response.status_code == 401
