"""The Ledger's command line: migrate its database and book the bus's events."""

import argparse
import logging
import signal
import sys
from collections.abc import Sequence

from meridian.environment import MissingSettingError, required_env
from meridian.ledger.service import consume_events
from meridian.postgres import upgrade_to_head
from meridian.telemetry import telemetry


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="meridian-ledger", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "migrate", help="bring the database schema up to date (MERIDIAN_LEDGER_OWNER_DATABASE_URL)"
    )
    commands.add_parser(
        "consume",
        help="book the bus's events until stopped "
        "(MERIDIAN_LEDGER_DATABASE_URL, MERIDIAN_KAFKA_BOOTSTRAP_SERVERS)",
    )
    arguments = parser.parse_args(argv)

    try:
        if arguments.command == "migrate":
            upgrade_to_head(
                required_env("MERIDIAN_LEDGER_OWNER_DATABASE_URL"), "meridian.ledger:migrations"
            )
            print("The Ledger database is up to date")
        else:
            consume()
    except MissingSettingError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


def consume() -> None:
    database_url = required_env("MERIDIAN_LEDGER_DATABASE_URL")
    bootstrap_servers = required_env("MERIDIAN_KAFKA_BOOTSTRAP_SERVERS")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # Without a handler, the first process of a container ignores SIGTERM.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with telemetry("ledger"):
        consume_events(database_url, bootstrap_servers)
