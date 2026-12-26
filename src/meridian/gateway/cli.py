"""The gateway's command line: migrate its database, create Users and relay the outbox."""

import argparse
import getpass
import logging
import re
import signal
import sys
from collections.abc import Sequence

import psycopg

from meridian.environment import MissingSettingError, required_env
from meridian.gateway._credentials import (
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    USERNAME_PATTERN,
    hash_password,
)
from meridian.gateway._relay import relay_outbox
from meridian.gateway._sessions import Role
from meridian.postgres import upgrade_to_head
from meridian.telemetry import telemetry


class CommandError(Exception):
    """A mistake the Operator can fix, reported without a traceback."""


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="meridian-gateway", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "migrate", help="bring the database schema up to date (MERIDIAN_GATEWAY_OWNER_DATABASE_URL)"
    )
    create = commands.add_parser(
        "create-user",
        help="create a User (MERIDIAN_GATEWAY_OPERATOR_DATABASE_URL)",
        description="Create a User. The password is prompted for, or read from piped stdin.",
    )
    create.add_argument("username")
    create.add_argument("--role", required=True, choices=[role.value for role in Role])
    commands.add_parser(
        "relay",
        help="publish the outbox to the bus until stopped "
        "(MERIDIAN_GATEWAY_RELAY_DATABASE_URL, MERIDIAN_KAFKA_BOOTSTRAP_SERVERS)",
    )
    arguments = parser.parse_args(argv)

    try:
        if arguments.command == "migrate":
            upgrade_to_head(
                required_env("MERIDIAN_GATEWAY_OWNER_DATABASE_URL"), "meridian.gateway:migrations"
            )
            print("The gateway database is up to date")
        elif arguments.command == "relay":
            relay()
        else:
            create_user(arguments.username, Role(arguments.role))
            print(f"Created {arguments.role} {arguments.username}")
    except (CommandError, MissingSettingError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


def create_user(username: str, role: Role) -> None:
    database_url = required_env("MERIDIAN_GATEWAY_OPERATOR_DATABASE_URL")
    if not re.fullmatch(USERNAME_PATTERN, username):
        raise CommandError(
            "a username is up to 63 lowercase letters, digits, dots, dashes or underscores, "
            "starting with a letter or digit"
        )
    password = read_password()
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise CommandError(
            f"a password needs at least {MIN_PASSWORD_LENGTH} "
            f"and at most {MAX_PASSWORD_LENGTH} characters"
        )
    try:
        with psycopg.connect(database_url) as connection:
            connection.execute(
                "INSERT INTO users (username, password_hash, role) VALUES (%s, %s, %s)",
                (username, hash_password(password), role.value),
            )
    except psycopg.errors.UniqueViolation:
        raise CommandError(f"a User named {username} already exists") from None


def relay() -> None:
    database_url = required_env("MERIDIAN_GATEWAY_RELAY_DATABASE_URL")
    bootstrap_servers = required_env("MERIDIAN_KAFKA_BOOTSTRAP_SERVERS")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # Without a handler, the first process of a container ignores SIGTERM.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with telemetry("gateway-relay"):
        relay_outbox(database_url, bootstrap_servers)


def read_password() -> str:
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\r\n")
    password = getpass.getpass("Password: ")
    if getpass.getpass("Repeat password: ") != password:
        raise CommandError("the passwords do not match")
    return password
