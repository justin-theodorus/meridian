"""`python -m meridian.bot` with the reference strategy on a live Simulator, all as processes."""

import json
import signal
import sys
import time
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path

import pytest
from fake_binance import depth_update, trade
from processes import running

from meridian.bot.__main__ import main
from meridian.gateway import GatewaySettings, _ticks
from meridian.gateway.marks import MarkSource
from meridian.gateway.venue import Venue, VenueAdapter

from .conftest import RunGateway
from .live_bot import listening, new_api_key
from .live_simulator import LiveSimulator, live_simulator

TIMEOUT_SECONDS = 30
QUANTITY = "0.01"


@pytest.fixture
def simulator(tmp_path: Path, tick_bus: str) -> Iterator[LiveSimulator]:
    with live_simulator(tmp_path / "tape", tick_bus) as simulator:
        yield simulator


@pytest.fixture
def venues() -> Mapping[Venue, VenueAdapter]:
    return {}


@pytest.fixture
def mark_source() -> MarkSource | None:
    return None


@pytest.fixture
def gateway_settings(
    gateway_settings: GatewaySettings, simulator: LiveSimulator, tick_bus: str
) -> GatewaySettings:
    return replace(gateway_settings, simulator_url=simulator.url, kafka_bootstrap_servers=tick_bus)


def test_the_reference_strategy_trades_live_without_changes(
    simulator: LiveSimulator, run_gateway: RunGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_ticks, "RETRY_SECONDS", 0.05)
    params = {"timer_interval_ns": 200_000_000, "max_exposure": 2_000_000}
    with (
        simulator.running(),
        run_gateway() as [trader],
        listening(trader.client) as url,
        running(
            sys.executable,
            *("-m", "meridian.bot", "--symbol", "BTCUSDT", "--params", json.dumps(params)),
            MERIDIAN_GATEWAY_URL=url,
            MERIDIAN_ACCOUNT_ID=trader.account_id,
            MERIDIAN_API_KEY=new_api_key(trader),
        ) as bot,
    ):

        def orders(side: str) -> list[dict[str, str]]:
            return [each for each in trader.list() if each["side"] == side]

        def is_done() -> bool:
            filled = [
                [each for each in orders(side) if each["status"] == "FILLED"]
                for side in ("BUY", "SELL")
            ]
            # Only fills it was told about free the Exposure for more than two buys.
            return all(filled) and len(orders("BUY")) > 2

        deadline = time.monotonic() + TIMEOUT_SECONDS
        venue_sequence = 101
        while not is_done():
            assert bot.poll() is None, "the Bot ended"
            assert time.monotonic() < deadline, trader.list()
            # The market keeps trading through the best bid and the best ask in turn.
            venue_sequence += 1
            is_sell = venue_sequence % 2 == 0
            simulator.send_market(
                trade("BTCUSDT", venue_sequence, price="99" if is_sell else "102", is_sell=is_sell),
                depth_update(
                    "BTCUSDT",
                    venue_sequence,
                    venue_sequence,
                    bids=[("100.00", str(venue_sequence))],
                ),
            )
            time.sleep(0.1)

        bot.send_signal(signal.SIGTERM)
        assert bot.wait(TIMEOUT_SECONDS) == 0

        assert {each["price"] for each in orders("BUY")} == {"100"}
        assert {each["price"] for each in orders("SELL")} == {"101"}
        assert {each["quantity"] for each in trader.list()} == {QUANTITY}
        assert "REJECTED" not in {each["status"] for each in trader.list()}


@pytest.mark.parametrize(
    ("environment", "arguments", "message"),
    [
        ({"MERIDIAN_API_KEY": ""}, [], "MERIDIAN_API_KEY is not set"),
        ({"MERIDIAN_API_KEY": "secret\r"}, [], "unusual character"),
        ({"MERIDIAN_ACCOUNT_ID": "mine"}, [], "UUID"),
        ({}, ["--strategy", "pathlib:Path"], "is not a Strategy"),
        ({"MERIDIAN_GATEWAY_URL": "gateway:8000"}, [], "http or https URL"),
    ],
)
def test_it_says_what_is_wrong_before_it_trades(
    environment: dict[str, str],
    arguments: list[str],
    message: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = {
        "MERIDIAN_GATEWAY_URL": "http://127.0.0.1:1",
        "MERIDIAN_ACCOUNT_ID": "00000000-0000-0000-0000-000000000001",
        "MERIDIAN_API_KEY": "key",
        **environment,
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)

    assert main(["--symbol", "BTCUSDT", *arguments]) == 1

    error = capsys.readouterr().err
    assert message in error
    assert "secret" not in error
