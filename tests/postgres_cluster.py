"""A throwaway Postgres cluster, from locally installed binaries, with the deployment's roles.

It listens only on a Unix socket, so parallel test runs never share state or ports.
"""

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import psycopg
import psycopg.sql
import pytest

DEPLOY = Path(__file__).parents[1] / "deploy"


@dataclass(frozen=True)
class PostgresCluster:
    socket_directory: Path

    def url(self, role: str, database: str) -> str:
        return f"postgresql://{role}@/{database}?host={self.socket_directory}"

    def create_database(self, name: str, *, template: str = "template1") -> None:
        with psycopg.connect(self.url("postgres", "postgres"), autocommit=True) as connection:
            connection.execute(
                psycopg.sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    psycopg.sql.Identifier(name), psycopg.sql.Identifier(template)
                )
            )


@contextmanager
def running_cluster() -> Iterator[PostgresCluster]:
    binaries = _postgres_bin()
    # Not tmp_path: Unix socket paths are limited to about 100 characters.
    root = Path(tempfile.mkdtemp(prefix="meridian-pg-", dir="/tmp"))
    environment = {
        **os.environ,
        "LC_ALL": "C",
        "GATEWAY_APP_PASSWORD": "app",
        "GATEWAY_OPERATOR_PASSWORD": "operator",
        "GATEWAY_RELAY_PASSWORD": "relay",
        "LEDGER_APP_PASSWORD": "app",
    }
    data = root / "data"

    def run(*command: str | Path) -> None:
        subprocess.run(command, check=True, env=environment, stdout=subprocess.DEVNULL)

    try:
        run(binaries / "initdb", "-D", data, "-U", "postgres", "-A", "trust", "-E", "UTF8")
        options = f"-k {root} -c listen_addresses='' -c fsync=off"
        run(binaries / "pg_ctl", "-D", data, "-o", options, "-l", root / "log", "-w", "start")
        try:
            cluster = PostgresCluster(root)
            for service in ("gateway", "ledger"):
                run(
                    binaries / "psql",
                    *("-v", "ON_ERROR_STOP=1", "-f", DEPLOY / f"{service}-db" / "10-roles.sql"),
                    cluster.url("postgres", "postgres"),
                )
            yield cluster
        finally:
            run(binaries / "pg_ctl", "-D", data, "-m", "immediate", "-w", "stop")
    finally:
        shutil.rmtree(root)


def _postgres_bin() -> Path:
    if on_path := shutil.which("initdb"):
        return Path(on_path).parent
    installed = [
        *Path("/usr/lib/postgresql").glob("*/bin/initdb"),
        *Path("/opt/homebrew/opt").glob("postgresql@*/bin/initdb"),
    ]
    if not installed:
        pytest.fail("the database tests need Postgres 16 or later: no initdb found")
    newest = max(installed, key=lambda path: int(re.findall(r"\d+", str(path))[-1]))
    return newest.parent
