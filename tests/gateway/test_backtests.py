"""The registry of Backtests: its API, and the Backtest command that fills it."""

from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from market_tape import BTC, ask, bid, snapshot, trade, update, write_market_tape

from meridian.backtest import registry
from meridian.backtest.__main__ import main
from meridian.gateway import _backtests
from meridian.marketdata import Side

from .conftest import GATEWAY_URL, GatewayDatabaseUrls
from .live_bot import listening, new_api_key
from .trader import Trader

URL = "/v1/backtests"
SECOND = 10**9
SUMMARY = {
    "maker_fee_rate": "0.00100000",
    "taker_fee_rate": "0",
    "latency_ns": 0,
    "pnl": "-12.50000000",
    "max_drawdown": "20",
    "sharpe": None,
    "turnover": "100",
    "fees": "0.1",
    "fill_ratio": 0.5,
    "orders": 2,
    "refused_orders": 0,
    "fills": 1,
    "tape_records": 60,
    "gaps": 0,
}
RUN: dict[str, Any] = {
    "strategy": "JoinBestPrices",
    "params": {"order_quantity": 5},
    "symbols": [BTC],
    "tape_start": "2024-01-01T00:00:00Z",
    "tape_end": "2024-01-01T01:00:00Z",
    "queue_model": "pessimistic",
    "tape_hash": "0123456789abcdef",
    "output_hash": "fedcba9876543210",
    "summary": SUMMARY,
    "results_location": "/results/run",
    "pnl_curve": [{"timestamp": "2024-01-01T00:00:00Z", "pnl": "0", "drawdown": "0"}],
    "trades": [
        {
            "fill_id": "7-0",
            "timestamp": "2024-01-01T00:30:00Z",
            "symbol": BTC,
            "side": "BUY",
            "price": "60000",
            "quantity": "0.5",
            "fee": "0.1",
        }
    ],
}


def register(client: TestClient, **changes: Any) -> dict[str, Any]:
    response = client.post(URL, json={**RUN, **changes})
    assert response.status_code == 201, response.text
    backtest: dict[str, Any] = response.json()
    return backtest


def as_bot(trader: Trader, new_client: Callable[[], TestClient]) -> TestClient:
    client = new_client()
    client.headers["Authorization"] = f"Bearer {new_api_key(trader)}"
    return client


def test_a_registered_run_is_listed_and_can_be_viewed(trader: Trader) -> None:
    registered = register(trader.client)

    assert trader.client.get(URL).json() == [registered]
    assert registered["queue_model"] == "pessimistic"
    assert registered["output_hash"] == RUN["output_hash"]
    assert registered["summary"]["pnl"] == "-12.5"
    assert "trades" not in registered
    viewed = trader.client.get(f"{URL}/{registered['id']}").json()
    assert viewed == {**registered, "pnl_curve": RUN["pnl_curve"], "trades": RUN["trades"]}


def test_runs_are_listed_latest_first_in_pages(trader: Trader) -> None:
    ids = [register(trader.client, results_location=f"/{n}")["id"] for n in range(3)]

    first = trader.client.get(URL, params={"limit": 2}).json()
    second = trader.client.get(URL, params={"limit": 2, "before": first[-1]["id"]}).json()

    assert [run["id"] for run in first + second] == ids[::-1]


def test_a_repeated_registration_adds_nothing(trader: Trader) -> None:
    assert register(trader.client) == register(trader.client)

    assert len(trader.client.get(URL).json()) == 1


def test_an_api_key_registers_for_its_accounts_owner_but_cannot_read(
    trader: Trader, new_client: Callable[[], TestClient]
) -> None:
    bot = as_bot(trader, new_client)

    registered = register(bot)

    assert trader.client.get(URL).json() == [registered]
    assert bot.get(URL).status_code == 403
    assert bot.get(f"{URL}/{registered['id']}").status_code == 403


def test_another_user_cannot_see_a_run(
    trader: Trader, new_trader: Callable[[str], Trader], database: GatewayDatabaseUrls
) -> None:
    run_id = register(trader.client)["id"]
    mallory = new_trader("mallory")

    assert mallory.client.get(URL).json() == []
    assert mallory.client.get(f"{URL}/{run_id}").status_code == 404
    with closing(psycopg.connect(database.app)) as connection:
        for account_id, seen in ((mallory.account_id, 0), (trader.account_id, 1)):
            connection.execute("SELECT set_config('meridian.account_id', %s, true)", (account_id,))
            assert len(connection.execute("SELECT FROM backtests").fetchall()) == seen
            connection.commit()
        assert connection.execute("SELECT FROM backtests").fetchall() == []


def test_a_run_cannot_be_registered_for_another_user(
    trader: Trader, new_trader: Callable[[str], Trader], database: GatewayDatabaseUrls
) -> None:
    mallory = new_trader("mallory")
    register(mallory.client)

    with closing(psycopg.connect(database.app)) as connection:
        connection.execute(
            "SELECT set_config('meridian.account_id', %s, true)", (mallory.account_id,)
        )
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
            connection.execute(
                """
                INSERT INTO backtests
                SELECT (jsonb_populate_record(b, jsonb_build_object(
                    'id', gen_random_uuid(), 'user_id', gen_random_uuid()))).* FROM backtests b
                """
            )


def test_strangers_and_other_sites_are_refused(
    trader: Trader, new_client: Callable[[], TestClient]
) -> None:
    assert new_client().post(URL, json=RUN).status_code == 401
    assert new_client().get(URL).status_code == 401
    foreign = trader.client.post(URL, json=RUN, headers={"Origin": "https://evil.test"})
    assert foreign.status_code == 403
    own = trader.client.post(URL, json=RUN, headers={"Origin": GATEWAY_URL})
    assert own.status_code == 201


def test_a_results_location_is_kept_as_text_and_never_opened(
    trader: Trader, tmp_path: Path
) -> None:
    secret = tmp_path / "summary.parquet"
    secret.write_text("secret")

    run_id = register(trader.client, results_location=str(tmp_path), trades=[])["id"]

    viewed = trader.client.get(f"{URL}/{run_id}")
    assert viewed.json()["results_location"] == str(tmp_path)
    assert viewed.json()["trades"] == []
    assert "secret" not in viewed.text


@pytest.mark.parametrize(
    "changes",
    [
        {"queue_model": "optimistic"},
        {"output_hash": "not a hash"},
        {"symbols": []},
        {"strategy": "a\x00b"},
        {"params": {"a": "\x00"}},
        {"params": {"a": "x" * 10_000}},
        {"summary": {**SUMMARY, "pnl": 1.5}},
        {"summary": {**SUMMARY, "pnl": "NaN"}},
        {"summary": {**SUMMARY, "fills": 0}},
        {"tape_end": "2023-01-01T00:00:00Z"},
        {"tape_start": "2024-01-01T00:00:00"},
        {"tape_end": "9999-12-31T23:59:59-12:00"},
        {"pnl_curve": RUN["pnl_curve"] * (_backtests.MAX_CURVE_POINTS + 1)},
        {"trades": [{**RUN["trades"][0], "price": "-1"}]},
    ],
)
def test_an_unusable_run_is_refused(trader: Trader, changes: dict[str, Any]) -> None:
    response = trader.client.post(URL, json={**RUN, **changes})

    assert response.status_code == 422, response.text
    assert trader.client.get(URL).json() == []


@pytest.mark.parametrize(
    "body",
    [b"", b"[]", b"{", b'{"params": {"a": NaN}}', b'{"params": {"a": "\\ud800"}}', b"\xff"],
)
def test_a_body_that_is_not_a_run_is_refused(trader: Trader, body: bytes) -> None:
    assert trader.client.post(URL, content=body).status_code == 422


def test_a_body_that_is_too_large_is_refused(trader: Trader) -> None:
    response = trader.client.post(URL, content=b" " * (_backtests.MAX_BODY_BYTES + 1))

    assert response.status_code == 413


def test_a_body_of_unknown_fields_is_not_answered_with_an_error_for_each(trader: Trader) -> None:
    response = trader.client.post(URL, json={str(number): 0 for number in range(100_000)})

    assert response.status_code == 422
    assert len(response.content) < 10_000


def test_huge_numbers_in_params_come_back_as_they_were_sent(trader: Trader) -> None:
    register(trader.client, params={"a": 1e308})

    assert "1e+308" in trader.client.get(URL).text


def test_registrations_are_limited_per_user(
    trader: Trader, new_client: Callable[[], TestClient]
) -> None:
    bot = as_bot(trader, new_client)
    for _ in range(_backtests.REGISTRATIONS_AT_ONCE + 5):
        response = trader.client.post(URL, content=b"")
        if response.status_code == 429:
            break

    assert response.status_code == 429
    assert int(response.headers["Retry-After"]) >= 1
    assert bot.post(URL, content=b"").status_code == 429


def test_the_command_sends_no_more_than_the_gateway_takes() -> None:
    assert registry.MAX_CURVE_POINTS == _backtests.MAX_CURVE_POINTS
    assert registry.MAX_TRADES == _backtests.MAX_TRADES


@pytest.fixture
def tape(tmp_path: Path) -> Path:
    records = [
        (i * SECOND, trade(Side.SELL, "98", "1") if i % 2 else update(ask("100", str(i % 4))))
        for i in range(1, 200)
    ]
    return write_market_tape(
        tmp_path / "tape", [(0, snapshot(bid("99", "5"), ask("101", "5"))), *records]
    )


def test_the_backtest_command_registers_its_run(
    trader: Trader, tape: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "run"
    monkeypatch.setenv("MERIDIAN_API_KEY", new_api_key(trader))
    with listening(trader.client) as url:
        monkeypatch.setenv("MERIDIAN_GATEWAY_URL", url)
        assert main([str(tape), "--symbol", BTC, "--out", str(out)]) == 0
        assert registry.main([str(out)]) == 0

    [run] = trader.client.get(URL).json()
    assert run["strategy"] == "JoinBestPrices"
    assert run["queue_model"] == "proportional"
    assert run["results_location"] == str(out)
    viewed = trader.client.get(f"{URL}/{run['id']}").json()
    assert len(viewed["trades"]) == run["summary"]["fills"] > 0
    assert viewed["pnl_curve"][-1]["pnl"] == run["summary"]["pnl"]
    drawdowns = [float(point["drawdown"]) for point in viewed["pnl_curve"]]
    assert max(drawdowns) == float(run["summary"]["max_drawdown"])


def test_a_sweep_registers_each_of_its_runs(
    trader: Trader, tape: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sweep = ["--sweep", '{"order_quantity": [1000000, 2000000]}', "--processes", "1"]
    monkeypatch.setenv("MERIDIAN_API_KEY", new_api_key(trader))
    with listening(trader.client) as url:
        monkeypatch.setenv("MERIDIAN_GATEWAY_URL", url)
        assert main([str(tape), "--symbol", BTC, "--out", str(tmp_path / "out"), *sweep]) == 0

    runs = trader.client.get(URL).json()
    assert [run["params"]["order_quantity"] for run in runs] == [2_000_000, 1_000_000]
