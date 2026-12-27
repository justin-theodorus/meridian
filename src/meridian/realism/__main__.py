"""Compare a finished testnet run with the Tape: `python -m meridian.realism <tape> --out <dir>`.

MERIDIAN_GATEWAY_URL, MERIDIAN_ACCOUNT_ID and MERIDIAN_API_KEY name the run, as for the Bot. The
README beside this file has the steps of a run.
"""

import argparse
import asyncio
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import httpx

from meridian.backtest import EmptyTapeRangeError
from meridian.bot import GatewayClient, GatewayRefusedError
from meridian.environment import MissingSettingError, required_env
from meridian.gateway_access import require_api_key, require_http_url
from meridian.realism import (
    REPORT_FILE,
    LiveRun,
    NothingToCompareError,
    compare_run,
    live_run,
    write_report,
)
from meridian.tape import TapeCorruptError

_TESTNET = "binance_testnet"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class WrongVenueError(Exception):
    """The Account does not trade on the testnet."""


def main(arguments: Sequence[str] | None = None) -> int:
    options = _parser().parse_args(arguments)
    if options.out.exists():
        # Checked before the replays, which can take minutes.
        print(f"{options.out} already exists", file=sys.stderr)
        return 1
    try:
        gateway = GatewayClient(
            require_http_url(required_env("MERIDIAN_GATEWAY_URL")),
            UUID(required_env("MERIDIAN_ACCOUNT_ID")),
            require_api_key(required_env("MERIDIAN_API_KEY")),
        )
        run = asyncio.run(_read_run(gateway, options.start_ns, options.until_ns))
        comparison = compare_run(run, options.tape, until_ns=options.until_ns)
        write_report(comparison, options.out)
    except (
        EmptyTapeRangeError,
        GatewayRefusedError,
        MissingSettingError,
        NothingToCompareError,
        OSError,
        TapeCorruptError,
        ValueError,
        WrongVenueError,
        httpx.TransportError,
    ) as error:
        print(str(error) or repr(error), file=sys.stderr)
        return 1
    print((options.out / REPORT_FILE).read_text(encoding="utf-8"))
    print(f"written to {options.out}")
    return 0


async def _read_run(gateway: GatewayClient, start_ns: int | None, until_ns: int | None) -> LiveRun:
    async with gateway:
        if (venue := await gateway.venue()) != _TESTNET:
            raise WrongVenueError(f"the Account is routed to {venue}, not to {_TESTNET}")
        read_at_ns = time.time_ns()
        history = await gateway.history()
    return live_run(history, read_at_ns, start_ns=start_ns, until_ns=until_ns)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m meridian.realism",
        description="Compare an Account's testnet fills with the Simulator's for the same Orders.",
    )
    parser.add_argument("tape", type=Path, help="the recorder's Tape directory")
    parser.add_argument("--out", type=Path, required=True, help="new directory for the report")
    time_help = "ISO 8601 time with a UTC offset"
    parser.add_argument(
        "--from",
        dest="start_ns",
        type=_time_ns,
        help=f"leave out Orders from before, {time_help}, default: the Account's first Order",
    )
    parser.add_argument(
        "--until",
        dest="until_ns",
        type=_time_ns,
        help=f"where the comparison ends, {time_help}, default: the end of the Tape",
    )
    return parser


def _time_ns(text: str) -> int:
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise argparse.ArgumentTypeError(f"{text} needs a UTC offset, such as {text}Z")
    return (moment - _EPOCH) // timedelta(microseconds=1) * 1000


if __name__ == "__main__":
    sys.exit(main())
