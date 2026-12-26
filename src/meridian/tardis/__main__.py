"""Import a free day onto a Tape: `python -m meridian.tardis 2024-01-01`."""

import argparse
import logging
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from meridian.tardis._api import TardisError
from meridian.tardis.importer import import_day

logger = logging.getLogger(__name__)


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m meridian.tardis",
        description="Import a free first-of-month Binance raw day from Tardis.dev onto a Tape.",
    )
    parser.add_argument("day", type=date.fromisoformat, help="first day of a month, YYYY-MM-DD")
    parser.add_argument("--data-dir", type=Path, default=Path("data"), help="default: data")
    options = parser.parse_args(arguments)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        print(import_day(options.day, options.data_dir))
    except TardisError as error:
        logger.error("%s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
