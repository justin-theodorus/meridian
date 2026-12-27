"""Run a strategy live until SIGTERM or SIGINT: `python -m meridian.bot --symbol BTCUSDT`.

MERIDIAN_GATEWAY_URL, MERIDIAN_ACCOUNT_ID and MERIDIAN_API_KEY say where and as whom.
"""

import argparse
import asyncio
import contextlib
import json
import logging
import signal
import sys
from collections.abc import Coroutine, Sequence
from uuid import UUID

from meridian.backtest.loading import REFERENCE_STRATEGY, load_strategy
from meridian.bot.gateway import (
    GatewayRefusedError,
    SubmitUnansweredError,
)
from meridian.bot.runner import FellBehindError, run_bot
from meridian.environment import MissingSettingError, required_env
from meridian.gateway_access import require_api_key, require_http_url


async def _until_stopped(bot: Coroutine[None, None, None]) -> None:
    running = asyncio.ensure_future(bot)
    loop = asyncio.get_running_loop()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signal_number, running.cancel)
    with contextlib.suppress(asyncio.CancelledError):
        await running


def main(arguments: Sequence[str] | None = None) -> int:
    options = _parser().parse_args(arguments)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # httpx logs every request.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        bot = run_bot(
            load_strategy(options.strategy, options.params),
            options.symbols,
            gateway_url=require_http_url(required_env("MERIDIAN_GATEWAY_URL")),
            account_id=UUID(required_env("MERIDIAN_ACCOUNT_ID")),
            api_key=require_api_key(required_env("MERIDIAN_API_KEY")),
        )
    except (MissingSettingError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    try:
        asyncio.run(_until_stopped(bot))
    except (FellBehindError, GatewayRefusedError, SubmitUnansweredError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m meridian.bot",
        description="Run a strategy live for one Account through the gateway.",
    )
    parser.add_argument(
        "--symbol", dest="symbols", action="append", required=True, help="repeat for several"
    )
    parser.add_argument(
        "--strategy", default=REFERENCE_STRATEGY, help="module:Class, default: %(default)s"
    )
    parser.add_argument(
        "--params", type=json.loads, default={}, help="JSON object of the strategy's arguments"
    )
    return parser


if __name__ == "__main__":
    sys.exit(main())
