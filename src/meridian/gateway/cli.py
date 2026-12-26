"""The Operator's command line: migrate the gateway database and create Users."""

import argparse
import getpass
import re
import sys
from collections.abc import Sequence

import psycopg

from meridian.gateway._credentials import (
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    USERNAME_PATTERN,
    hash_password,
)
from meridian.gateway._sessions import Role
from meridian.gateway.migrations import upgrade_to_head
from meridian.gateway.settings import MissingSettingError, required_env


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
    arguments = parser.parse_args(argv)

    try:
        if arguments.command == "migrate":
            upgrade_to_head(required_env("MERIDIAN_GATEWAY_OWNER_DATABASE_URL"))
            print("The gateway database is up to date")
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


def read_password() -> str:
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\r\n")
    password = getpass.getpass("Password: ")
    if getpass.getpass("Repeat password: ") != password:
        raise CommandError("the passwords do not match")
    return password
