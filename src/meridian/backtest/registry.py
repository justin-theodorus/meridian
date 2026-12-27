"""Registers finished Backtests with the gateway, for the dashboard to show.

The Backtest command does this itself. To do it for results it could not register:
`python -m meridian.backtest.registry <results directory>...`, with MERIDIAN_GATEWAY_URL and
MERIDIAN_API_KEY set. Registering the same results again adds nothing.
"""

import argparse
import json
import math
import os
import shlex
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import polars as pl

from meridian.backtest.results import PNL_CURVE_FILE, SUMMARY_FILE, TRADES_FILE
from meridian.environment import MissingSettingError, required_env
from meridian.gateway_access import is_exposed, require_api_key, require_http_url

MAX_CURVE_POINTS = 2_000
"""The most that the gateway takes. A longer curve is thinned out."""
MAX_TRADES = 5_000
"""The most that the gateway takes. The first ones are sent."""
_POINTS_PER_BUCKET = 3
_REQUEST_TIMEOUT_SECONDS = 30
_RETRY_DELAYS_SECONDS = (0.5, 1.0, 2.0, 4.0, 8.0)
_MAX_RETRY_AFTER_SECONDS = 60
_RUN_FIELDS = ("strategy", "symbols", "queue_model", "tape_hash", "output_hash")
_FIGURES = (
    "maker_fee_rate",
    "taker_fee_rate",
    "latency_ns",
    "pnl",
    "max_drawdown",
    "sharpe",
    "turnover",
    "fees",
    "fill_ratio",
    "orders",
    "refused_orders",
    "fills",
    "tape_records",
    "gaps",
)


# The run itself is at fault, so the gateway may still take the next one.
_REFUSALS_OF_ONE_RUN = (
    httpx.codes.REQUEST_ENTITY_TOO_LARGE,
    httpx.codes.UNPROCESSABLE_ENTITY,
)


class RunRefusedError(Exception):
    """This run cannot be registered. The next one may be."""


class GatewayUnavailableError(Exception):
    """The gateway takes no run now, or none with this API key."""


@dataclass(frozen=True, slots=True)
class Registry:
    gateway_url: str
    api_key: str = field(repr=False)
    """Of any Account of the User that the Backtests are for."""

    def register(self, directories: Sequence[Path]) -> dict[Path, str]:
        """Register the results in each directory. Returns why, for each one that was not."""
        failures: dict[Path, str] = {}
        with httpx.Client(
            base_url=self.gateway_url,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            timeout=_REQUEST_TIMEOUT_SECONDS,
        ) as client:
            for index, directory in enumerate(directories):
                try:
                    _send(client, _encode(directory))
                except RunRefusedError as error:
                    failures[directory] = str(error)
                except GatewayUnavailableError as error:
                    return failures | dict.fromkeys(directories[index:], str(error))
        return failures


def registry_from_env() -> Registry | None:
    """The gateway that the environment names, or None if it names none.

    Raises MissingSettingError or ValueError if the settings are incomplete or unusable.
    """
    names = ("MERIDIAN_GATEWAY_URL", "MERIDIAN_API_KEY")
    if not any(os.environ.get(name) for name in names):
        return None
    url, api_key = (required_env(name) for name in names)
    return Registry(require_http_url(url), require_api_key(api_key))


def _encode(directory: Path) -> bytes:
    try:
        registration = read_registration(directory)
    except (OSError, pl.exceptions.PolarsError) as error:
        raise RunRefusedError(f"it has no readable results: {error}") from error
    try:
        return json.dumps(registration, allow_nan=False).encode()
    except ValueError as error:
        raise RunRefusedError(f"it has a number that JSON cannot hold: {error}") from error


def read_registration(directory: Path) -> dict[str, Any]:
    """What the gateway is told about the run whose Parquet files are in `directory`."""
    (summary,) = pl.read_parquet(directory / SUMMARY_FILE).rows(named=True)
    trades = pl.read_parquet(directory / TRADES_FILE, n_rows=MAX_TRADES)
    return {
        **{name: summary[name] for name in _RUN_FIELDS},
        "params": json.loads(summary["params"]),
        "tape_start": _time(summary["start"]),
        "tape_end": _time(summary["end"]),
        "summary": {name: _json_value(summary[name]) for name in _FIGURES},
        "results_location": str(directory.resolve()),
        "pnl_curve": [
            {
                "timestamp": _time(point["timestamp"]),
                "pnl": _amount(point["pnl"]),
                "drawdown": _amount(point["drawdown"]),
            }
            for point in _curve(directory).iter_rows(named=True)
        ],
        "trades": [
            {
                "fill_id": trade["fill_id"],
                "timestamp": _time(trade["timestamp"]),
                "symbol": trade["symbol"],
                "side": trade["side"],
                "price": _amount(trade["price"]),
                "quantity": _amount(trade["quantity"]),
                "fee": _amount(trade["fee"]),
            }
            for trade in trades.iter_rows(named=True)
        ],
    }


def _curve(directory: Path) -> pl.DataFrame:
    """The P&L curve with the drawdown at each point, thinned out to what the gateway takes.

    Of each stretch it keeps the lowest and highest P&L and the deepest drawdown, so the peaks and
    the maximum drawdown stay exact.
    """
    curve = pl.read_parquet(directory / PNL_CURVE_FILE).with_columns(
        drawdown=pl.col("pnl").cum_max() - pl.col("pnl")
    )
    if curve.height <= MAX_CURVE_POINTS:
        return curve
    # Two less, for the first and the last point.
    buckets = (MAX_CURVE_POINTS - 2) // _POINTS_PER_BUCKET
    size = math.ceil(curve.height / buckets)
    numbered = curve.with_row_index("row")
    kept = numbered.group_by(pl.col("row") // size).agg(
        lowest=pl.col("row").get(pl.col("pnl").arg_min()),
        highest=pl.col("row").get(pl.col("pnl").arg_max()),
        deepest=pl.col("row").get(pl.col("drawdown").arg_max()),
    )
    rows = {0, curve.height - 1}.union(*(kept[name] for name in ("lowest", "highest", "deepest")))
    return curve[sorted(rows)]


def _send(client: httpx.Client, registration: bytes) -> None:
    """Retry until there is a clear answer. A repeat of a registration that got through is safe."""
    for delay in (*_RETRY_DELAYS_SECONDS, None):
        try:
            response = client.post("/v1/backtests", content=registration)
        except httpx.TransportError as error:
            problem = repr(error)
        else:
            if response.is_success:
                return
            problem = f"HTTP {response.status_code}: {response.text[:500]}"
            if response.status_code == httpx.codes.TOO_MANY_REQUESTS:
                delay = delay and _retry_after(response, delay)
            elif response.status_code in _REFUSALS_OF_ONE_RUN:
                raise RunRefusedError(f"the gateway refused it with {problem}")
            elif not response.is_server_error:
                raise GatewayUnavailableError(f"the gateway refused it with {problem}")
        if delay is None:
            raise GatewayUnavailableError(f"the gateway did not take it: {problem}")
        time.sleep(delay)


def _retry_after(response: httpx.Response, default: float) -> float:
    value = response.headers.get("retry-after", "")
    return min(int(value), _MAX_RETRY_AFTER_SECONDS) if value.isdecimal() else default


def _json_value(value: Any) -> Any:
    return _amount(value) if isinstance(value, Decimal) else value


def _amount(value: Decimal) -> str:
    return format(value, "f")


def _time(value: datetime) -> str:
    return value.isoformat()


def register_all(registry: Registry, directories: Sequence[Path]) -> bool:
    """Register the runs and say how it went. False if one could not be registered."""
    if is_exposed(registry.gateway_url):
        print(
            "The API key travels unencrypted; use https beyond a private network", file=sys.stderr
        )
    failures = registry.register(directories)
    if len(failures) < len(directories):
        print(f"registered     {len(directories) - len(failures)} with the gateway")
    if not failures:
        return True
    for directory, reason in failures.items():
        print(f"Not registered: {directory}: {reason}", file=sys.stderr)
    print(
        "The results are kept. Register them with: python -m meridian.backtest.registry "
        + shlex.join(str(directory) for directory in failures),
        file=sys.stderr,
    )
    return False


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m meridian.backtest.registry",
        description="Register the results of Backtests with the gateway.",
    )
    parser.add_argument("directories", type=Path, nargs="+", help="results of one run each")
    options = parser.parse_args(arguments)
    try:
        registry = registry_from_env()
        if registry is None:
            raise MissingSettingError("MERIDIAN_GATEWAY_URL and MERIDIAN_API_KEY are not set")
    except (MissingSettingError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0 if register_all(registry, options.directories) else 1


if __name__ == "__main__":
    sys.exit(main())
