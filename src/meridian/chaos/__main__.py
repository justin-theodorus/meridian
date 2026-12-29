"""Run chaos scenarios on a running stack: `python -m meridian.chaos --project <name> <scenario>`.

The README beside this file says what the stack and the Accounts must be like.
"""

import argparse
import asyncio
import logging
import os
import signal
import sys
from collections.abc import Callable, Sequence
from decimal import Decimal
from functools import partial
from pathlib import Path

import httpx

from meridian.chaos._bots import Pace, parse_accounts
from meridian.chaos._compose import ComposeStack
from meridian.chaos._pods import PodStack
from meridian.chaos._results import REPORT_FILE, RunResult, save_result
from meridian.chaos._run import Plan, run_scenario
from meridian.chaos._scenarios import SCENARIOS
from meridian.chaos._stack import StackError
from meridian.environment import MissingSettingError, required_env
from meridian.gateway_access import require_http_url
from meridian.simulator.core import OrderRejectedError, to_units

_EVERY = "all"
_DEFAULT_OUT = Path("data/chaos")

logger = logging.getLogger(__name__)


def _stop_on_signals() -> None:
    """End this task on the first signal only, so that no second one interrupts the repair.

    `uv run` passes on a signal that the terminal has sent to both of them.
    """
    loop = asyncio.get_running_loop()
    running = asyncio.current_task()
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

    def stop() -> None:
        for each in signals:
            loop.add_signal_handler(each, lambda: None)
        logger.warning("Stopping, once the stack is repaired")
        if running is not None:
            running.cancel()

    for each in signals:
        loop.add_signal_handler(each, stop)


async def _run_all(names: Sequence[str], plan: Plan, out: Path) -> list[RunResult]:
    _stop_on_signals()
    results = []
    for name in names:
        result = await run_scenario(name, plan)
        path = save_result(result, out)
        _print(result, path)
        results.append(result)
    return results


def _print(result: RunResult, path: Path) -> None:
    print(
        f"{result.scenario}: {'pass' if result.is_passed else 'FAIL'}. "
        f"{result.orders} Orders, {result.fills} fills, {len(result.duplicate_fills)} duplicate "
        f"fills, {len(result.differences)} differences, {result.orders_under_way} Orders under way "
        f"in {len(result.faults)} faults. {path}",
        flush=True,
    )
    for problem in (*result.duplicate_fills, *result.differences, *result.problems):
        print(f"  {problem}", flush=True)


def main(arguments: Sequence[str] | None = None) -> int:
    options = _parser().parse_args(arguments)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # httpx logs every request.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # The Bot SDK warns of every try that fails, which here is the purpose.
    logging.getLogger("meridian.bot.gateway").setLevel(logging.ERROR)
    try:
        url = os.environ.get("MERIDIAN_GATEWAY_URL")
        plan = Plan(
            find_stack=(
                partial(PodStack.find, options.kind)
                if options.kind
                else partial(ComposeStack.find, options.project)
            ),
            target=options.target,
            accounts=parse_accounts(required_env("MERIDIAN_CHAOS_ACCOUNTS")),
            pace=Pace(
                symbol=options.symbol,
                quantity=to_units(options.quantity, "quantity"),
                bots_per_account=options.bots,
                orders_per_second=options.orders_per_second,
            ),
            rounds=options.rounds,
            trade_seconds=options.seconds,
            gateway_url=None if url is None else require_http_url(url),
        )
        names = _names(options.scenarios, has_toxiproxy=options.kind is None)
        results = asyncio.run(_run_all(names, plan, options.out))
    except asyncio.CancelledError:
        print("stopped before the end", file=sys.stderr)
        return 1
    except (
        MissingSettingError,
        OrderRejectedError,
        OSError,
        StackError,
        ValueError,
        httpx.HTTPError,
    ) as error:
        print(str(error) or repr(error), file=sys.stderr)
        return 1
    print(f"report: {options.out / REPORT_FILE}")
    return 0 if all(result.is_passed for result in results) else 1


def _names(asked: Sequence[str], *, has_toxiproxy: bool) -> list[str]:
    """The scenarios to run. `all` is every one that the stack can have."""
    possible = [
        name
        for name, scenario in SCENARIOS.items()
        if has_toxiproxy or not scenario.needs_toxiproxy
    ]
    if _EVERY in asked:
        return possible
    if impossible := [name for name in asked if name not in possible]:
        raise ValueError(
            f"{', '.join(impossible)} needs Toxiproxy, which only a Compose stack can have"
        )
    return list(asked)


def _positive[T: (int, float)](number: Callable[[str], T]) -> Callable[[str], T]:
    def parse(text: str) -> T:
        value = number(text)
        if not 0 < value < float("inf"):
            raise argparse.ArgumentTypeError(f"{text} is not above zero")
        return value

    return parse


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m meridian.chaos",
        description="Break a running stack while Bots trade on it, then compare the Ledger with "
        "the Venue. Exits with 1 on any difference, duplicate fill or lost Order.",
        epilog="MERIDIAN_CHAOS_ACCOUNTS names the Accounts to trade for, as "
        "<Account ID>:<API key> separated by spaces. MERIDIAN_GATEWAY_URL is optional. Scenarios: "
        + "; ".join(f"{name}: {scenario.summary}" for name, scenario in SCENARIOS.items()),
    )
    parser.add_argument("scenarios", nargs="+", choices=[*SCENARIOS, _EVERY], metavar="scenario")
    stack = parser.add_mutually_exclusive_group(required=True)
    stack.add_argument("--project", help="the Compose project to break, never guessed")
    stack.add_argument("--kind", metavar="CLUSTER", help="or the kind cluster, by killing pods")
    parser.add_argument(
        "--target", required=True, help="names the machine and the markets in the results"
    )
    parser.add_argument("--rounds", type=_positive(int), default=3, help="faults per scenario")
    parser.add_argument(
        "--seconds",
        type=_positive(float),
        default=5.0,
        help="of trading in each round after recovery",
    )
    parser.add_argument("--bots", type=_positive(int), default=2, help="per Account")
    parser.add_argument("--orders-per-second", type=_positive(float), default=2.0, help="per Bot")
    parser.add_argument("--symbol", default="BTCUSDT")
    parser.add_argument(
        "--quantity", type=Decimal, default=Decimal("0.0002"), help="of each Order, in the coin"
    )
    parser.add_argument("--out", type=Path, default=_DEFAULT_OUT, help="directory of the results")
    return parser


if __name__ == "__main__":
    sys.exit(main())
