"""Put load on a running stack: `python -m meridian.loadtest provision|run|knee --project <name>`.

The README beside this file says what is measured, and where each end of it is.
"""

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Callable, Sequence
from decimal import Decimal
from pathlib import Path

import httpx

from meridian.chaos._stack import StackError
from meridian.environment import MissingSettingError, required_env
from meridian.gateway_access import is_exposed, require_http_url
from meridian.loadtest._accounts import (
    SPARE_ACCOUNTS,
    AccountsFileError,
    load_accounts,
    provision,
    refuse_tracked_path,
)
from meridian.loadtest._results import REPORT_FILE, LoadResult, save_result, summarize
from meridian.loadtest._run import LoadTestError, Plan, find_gateway, find_knee, sustain
from meridian.loadtest._traffic import Instruction

_DEFAULT_ACCOUNTS = Path("data/loadtest/accounts.json")
_DEFAULT_OUT = Path("data/loadtest/results")
_PASSWORD = "MERIDIAN_LOADTEST_PASSWORD"

logger = logging.getLogger(__name__)


async def _provision(options: argparse.Namespace, gateway_url: str | None) -> None:
    refuse_tracked_path(options.accounts)
    password = required_env(_PASSWORD)
    if gateway_url is None:
        _, gateway_url = await find_gateway(options.project, None)
    _warn_if_exposed(gateway_url)
    accounts = await provision(
        gateway_url, options.username, password, options.bots, options.accounts
    )
    print(
        f"{len(accounts) - SPARE_ACCOUNTS} Bots have an Account and an API key, and there is a "
        f"spare one: {options.accounts}"
    )


async def _measure(options: argparse.Namespace, gateway_url: str | None) -> LoadResult:
    accounts = load_accounts(options.accounts)
    bots = options.bots or len(accounts) - SPARE_ACCOUNTS
    # The probes of the isolation need two.
    if not 2 <= bots <= len(accounts) - SPARE_ACCOUNTS:
        raise LoadTestError(
            f"{options.accounts} has Accounts for {len(accounts) - SPARE_ACCOUNTS} Bots, and a "
            "load test needs at least 2"
        )
    if gateway_url is not None:
        _warn_if_exposed(gateway_url)
    plan = Plan(
        project=options.project,
        target=options.target,
        accounts=accounts[: bots + SPARE_ACCOUNTS],
        instruction=Instruction(options.symbol, f"{options.quantity:f}"),
        seconds=options.seconds,
        warm_up_seconds=options.warm_up_seconds,
        settle_timeout_seconds=options.settle_seconds,
        gateway_url=gateway_url,
    )
    if options.command == "run":
        return await sustain(plan, options.rate)
    return await find_knee(plan, options.first_rate, options.highest_rate)


def _warn_if_exposed(gateway_url: str) -> None:
    if is_exposed(gateway_url):
        logger.warning("The API keys travel unencrypted; use https beyond a private network")


def _print(result: LoadResult, path: Path) -> None:
    print(summarize(result))
    for problem in result.problems:
        print(f"  PROBLEM {problem}")
    print(f"result: {path}\nreport: {path.parent / REPORT_FILE}")


def main(arguments: Sequence[str] | None = None) -> int:
    options = _parser().parse_args(arguments)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # httpx logs every request.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        url = os.environ.get("MERIDIAN_GATEWAY_URL")
        gateway_url = None if url is None else require_http_url(url)
        # httpx puts the address into its errors.
        if gateway_url is not None and "@" in gateway_url:
            raise ValueError("MERIDIAN_GATEWAY_URL must hold no username or password")
        if options.command == "provision":
            asyncio.run(_provision(options, gateway_url))
            return 0
        result = asyncio.run(_measure(options, gateway_url))
    except (
        AccountsFileError,
        LoadTestError,
        MissingSettingError,
        OSError,
        StackError,
        ValueError,
        httpx.HTTPError,
    ) as error:
        print(str(error) or repr(error), file=sys.stderr)
        return 1
    _print(result, save_result(result, options.out))
    return 1 if result.problems else 0


def _positive[T: (int, float, Decimal)](number: Callable[[str], T]) -> Callable[[str], T]:
    def parse(text: str) -> T:
        value = number(text)
        if not 0 < value < float("inf"):
            raise argparse.ArgumentTypeError(f"{text} is not above zero")
        return value

    return parse


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m meridian.loadtest",
        description="Measure order-to-ack under load, sent on a schedule that never waits. Exits "
        "with 1 if an Order was lost, an Account was not isolated or a submit limit did not hold; "
        "being slow is a result, not a failure.",
        epilog="MERIDIAN_GATEWAY_URL is needed only if the gateway is not reachable where Docker "
        "publishes its port.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    provision_ = commands.add_parser(
        "provision",
        help=f"make the Bots' Accounts and API keys; {_PASSWORD} is the User's password",
    )
    provision_.add_argument("--bots", type=_positive(int), default=2000)
    provision_.add_argument("--username", default="loadtest", help="the User who owns them")

    run = commands.add_parser("run", help="hold one rate, and test limits and isolation meanwhile")
    run.add_argument("--rate", type=_positive(float), default=500.0, help="Orders per second")
    run.add_argument("--seconds", type=_positive(float), default=600.0)

    knee = commands.add_parser("knee", help="find the rate at which p99 order-to-ack is too slow")
    knee.add_argument("--first-rate", type=_positive(float), default=25.0)
    knee.add_argument(
        "--highest-rate", type=_positive(float), help="by default as the submit limits allow"
    )
    knee.add_argument("--seconds", type=_positive(float), default=60.0, help="of each rate")

    for command in (provision_, run, knee):
        command.add_argument(
            "--project", required=True, help="the Compose project of the stack, never guessed"
        )
        command.add_argument(
            "--accounts", type=Path, default=_DEFAULT_ACCOUNTS, help="the file of the API keys"
        )
    for command in (run, knee):
        command.add_argument(
            "--target", required=True, help="names the machine and the market in the results"
        )
        command.add_argument("--bots", type=_positive(int), help="fewer than were provisioned")
        command.add_argument(
            "--warm-up-seconds", type=_positive(float), default=5.0, help="before measuring"
        )
        command.add_argument(
            "--settle-seconds",
            type=_positive(float),
            default=900.0,
            help="to wait at most until every fill is booked",
        )
        command.add_argument("--symbol", default="BTCUSDT")
        command.add_argument(
            "--quantity",
            type=_positive(Decimal),
            default=Decimal("0.00001"),
            help="of each Order, in the coin",
        )
        command.add_argument("--out", type=Path, default=_DEFAULT_OUT, help="for the results")
    return parser


if __name__ == "__main__":
    sys.exit(main())
