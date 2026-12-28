"""From a Bot on a Binance-routed Account to the realism report, on a fake testnet.

Its numbers show only that the report adds up. They say nothing about the real testnet.
"""

import re
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from market_tape import BTC, ask, bid, snapshot, trade, update, write_market_tape
from tick_bus import send, tick

from meridian.backtest import JoinBestPrices
from meridian.gateway import GatewaySettings, _stream, _ticks
from meridian.gateway._order_router import RESET_REASON
from meridian.gateway.venue import VenueCredentials
from meridian.marketdata import MarketRecord, Side
from meridian.realism.__main__ import main
from meridian.realism._live_run import VENUE_RESET_REASON

from .binance_trading import RunGateway, StartGateway, gateway_runner, wait_until
from .fake_binance import API_KEY, API_SECRET, FakeBinance
from .live_bot import listening, new_api_key, running_bot
from .trader import Trader

ORDERS = 12
QUANTITY = 20_000

type Record = tuple[int, MarketRecord]


@pytest.fixture(autouse=True)
def _retry_quickly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_ticks, "RETRY_SECONDS", 0.05)


@pytest.fixture(autouse=True)
def _send_the_history_in_many_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_stream, "BATCH_SIZE", 3)


@pytest.fixture
def gateway_settings(gateway_settings: GatewaySettings, tick_bus: str) -> GatewaySettings:
    return replace(gateway_settings, kafka_bootstrap_servers=tick_bus)


@pytest.fixture
def run_gateway(start_gateway: StartGateway, create_user: Callable[..., None]) -> RunGateway:
    return gateway_runner(start_gateway, create_user, VenueCredentials(API_KEY, API_SECRET))


@pytest.fixture
def connect(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str, str], None]:
    def set_environment(url: str, account_id: str, api_key: str) -> None:
        monkeypatch.setenv("MERIDIAN_GATEWAY_URL", url)
        monkeypatch.setenv("MERIDIAN_ACCOUNT_ID", account_id)
        monkeypatch.setenv("MERIDIAN_API_KEY", api_key)

    return set_environment


def trade_until_filled(trader: Trader, fake: FakeBinance, bus: str) -> list[Record]:
    """Let the Bot trade while the testnet fills its Orders, and return what a recorder wrote."""
    records: list[Record] = [(time.time_ns(), snapshot(bid("99", "5"), ask("101", "5")))]
    filled: set[str] = set()
    deadline = time.monotonic() + 30
    size = 5
    while len(filled) < ORDERS:
        assert time.monotonic() < deadline, trader.list()
        size += 1
        moved = tick(BTC, "99", "101", published_at=datetime.now(UTC))
        assert moved.bid is not None
        # Only the size moves, so that every Order joins the same prices.
        moved_bid = moved.bid.model_copy(update={"quantity": moved.bid.quantity * size})
        send(bus, moved.model_copy(update={"bid": moved_bid}))
        records.append((time.time_ns(), update(bid("99", str(size)))))
        time.sleep(0.1)
        for order in fake.orders:
            if order.client_order_id not in filled and len(filled) < ORDERS:
                filled.add(order.client_order_id)
                fake.fill(order.client_order_id, "0.0002", price=order.parameters["price"])
        # Trading through both prices fills every resting order in the Simulator.
        records.append((time.time_ns(), trade(Side.SELL, "98", "1")))
        records.append((time.time_ns(), trade(Side.BUY, "102", "1")))
    records.append((time.time_ns() + 10**9, update(bid("99", "1"))))
    return records


def test_one_command_reports_on_a_finished_run(
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
    tick_bus: str,
    connect: Callable[[str, str, str], None],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    strategy = JoinBestPrices(
        order_quantity=QUANTITY, max_exposure=100 * QUANTITY, timer_interval_ns=150_000_000
    )
    out = tmp_path / "report"
    with run_gateway() as trader, listening(trader.client) as url:
        api_key = new_api_key(trader)
        with running_bot(strategy, url, trader.account_id, api_key):
            records = trade_until_filled(trader, fake_binance, tick_bus)
        wait_until(
            lambda: sum(each["status"] == "FILLED" for each in trader.list()) == ORDERS,
            "the fills to be recorded",
        )
        placed = len(trader.list())
        tape = write_market_tape(tmp_path / "tape", records)
        connect(url, trader.account_id, api_key)

        assert main([str(tape), "--out", str(out)]) == 0, capsys.readouterr().err

    report = (out / "report.md").read_text()
    assert report in capsys.readouterr().out
    counted = [
        int(count) for count in re.findall(r"\| (?:Orders compared|Left out: .*?) \| (\d+)", report)
    ]
    assert sum(counted) == placed
    assert counted[0] >= ORDERS
    assert "| Orders filled in full in both markets |  | 12 | 12 |" in report
    assert "| Testnet fills that say maker or taker | 12 of 12 |" in report
    assert trader.account_id not in report


def test_the_report_knows_a_venue_reset_by_the_gateways_reason() -> None:
    assert VENUE_RESET_REASON == RESET_REASON


def test_an_account_on_the_simulator_is_refused(
    trader: Trader,
    connect: Callable[[str, str, str], None],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with listening(trader.client) as url:
        connect(url, trader.account_id, new_api_key(trader))

        assert main([str(tmp_path / "tape"), "--out", str(tmp_path / "report")]) == 1

    assert "routed to simulator, not to binance_testnet" in capsys.readouterr().err
    assert not (tmp_path / "report").exists()


def test_a_refused_api_key_is_reported(
    trader: Trader,
    connect: Callable[[str, str, str], None],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with listening(trader.client) as url:
        connect(url, trader.account_id, "wrong-key")

        assert main([str(tmp_path / "tape"), "--out", str(tmp_path / "report")]) == 1

    error = capsys.readouterr().err
    assert "HTTP 401" in error
    assert "wrong-key" not in error
