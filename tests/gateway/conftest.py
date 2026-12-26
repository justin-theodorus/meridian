"""Runs the gateway against a real Postgres: one throwaway cluster per run, one database per test.

The cluster comes from locally installed Postgres binaries and listens only on a Unix socket, so
parallel test runs never share state or ports.
"""

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Thread
from uuid import uuid4

import psycopg
import psycopg.sql
import pytest
from confluent_kafka import Producer
from fastapi.testclient import TestClient

from meridian.gateway import GatewaySettings, create_app
from meridian.gateway.binance_testnet import BinanceTestnet
from meridian.gateway.cli import main
from meridian.gateway.venue import Venue

from .fake_binance import FakeBinance
from .fake_venue import TIMEOUT_SECONDS, FakeVenue
from .trader import Trader

ROLES_SQL = Path(__file__).parents[2] / "deploy" / "gateway-db" / "10-roles.sql"
PASSWORD = "correct horse battery staple"
GATEWAY_URL = "https://gateway.test"
MASTER_KEY = bytes(range(32))


def _postgres_bin() -> Path:
    if on_path := shutil.which("initdb"):
        return Path(on_path).parent
    installed = [
        *Path("/usr/lib/postgresql").glob("*/bin/initdb"),
        *Path("/opt/homebrew/opt").glob("postgresql@*/bin/initdb"),
    ]
    if not installed:
        pytest.fail("the gateway tests need Postgres 16 or later: no initdb found")
    newest = max(installed, key=lambda path: int(re.findall(r"\d+", str(path))[-1]))
    return newest.parent


@dataclass(frozen=True)
class GatewayDatabaseUrls:
    owner: str
    app: str
    operator: str
    relay: str


@dataclass(frozen=True)
class PostgresCluster:
    socket_directory: Path

    def url(self, role: str, database: str) -> str:
        return f"postgresql://{role}@/{database}?host={self.socket_directory}"

    def urls(self, database: str) -> GatewayDatabaseUrls:
        return GatewayDatabaseUrls(
            owner=self.url("postgres", database),
            app=self.url("gateway_app", database),
            operator=self.url("gateway_operator", database),
            relay=self.url("gateway_relay", database),
        )


@pytest.fixture(scope="session")
def postgres() -> Iterator[PostgresCluster]:
    """A cluster with the deployment's roles and a migrated `gateway_template` database."""
    binaries = _postgres_bin()
    # Not tmp_path: Unix socket paths are limited to about 100 characters.
    root = Path(tempfile.mkdtemp(prefix="meridian-pg-", dir="/tmp"))
    environment = {**os.environ, "LC_ALL": "C"}
    data = root / "data"

    def run(*command: str | Path) -> None:
        subprocess.run(command, check=True, env=environment, stdout=subprocess.DEVNULL)

    try:
        run(binaries / "initdb", "-D", data, "-U", "postgres", "-A", "trust", "-E", "UTF8")
        options = f"-k {root} -c listen_addresses='' -c fsync=off"
        run(binaries / "pg_ctl", "-D", data, "-o", options, "-l", root / "log", "-w", "start")
        try:
            cluster = PostgresCluster(root)
            environment |= {
                "GATEWAY_APP_PASSWORD": "app",
                "GATEWAY_OPERATOR_PASSWORD": "operator",
                "GATEWAY_RELAY_PASSWORD": "relay",
            }
            run(
                binaries / "psql",
                *("-v", "ON_ERROR_STOP=1", "-f", ROLES_SQL),
                cluster.url("postgres", "postgres"),
            )
            _create_database(cluster, "gateway_template", template="template1")
            with pytest.MonkeyPatch.context() as patch:
                patch.setenv(
                    "MERIDIAN_GATEWAY_OWNER_DATABASE_URL", cluster.urls("gateway_template").owner
                )
                assert main(["migrate"]) == 0
            yield cluster
        finally:
            run(binaries / "pg_ctl", "-D", data, "-m", "immediate", "-w", "stop")
    finally:
        shutil.rmtree(root)


def _create_database(cluster: PostgresCluster, name: str, *, template: str) -> None:
    with psycopg.connect(cluster.url("postgres", "postgres"), autocommit=True) as connection:
        connection.execute(
            psycopg.sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                psycopg.sql.Identifier(name), psycopg.sql.Identifier(template)
            )
        )


@pytest.fixture
def database(postgres: PostgresCluster) -> GatewayDatabaseUrls:
    name = f"gateway_{uuid4().hex}"
    _create_database(postgres, name, template="gateway_template")
    return postgres.urls(name)


@pytest.fixture
def create_user(
    database: GatewayDatabaseUrls, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., None]:
    """Create a User the way an Operator does, through the CLI."""

    def create(username: str, *, role: str = "user", password: str = PASSWORD) -> None:
        monkeypatch.setenv("MERIDIAN_GATEWAY_OPERATOR_DATABASE_URL", database.operator)
        monkeypatch.setattr("meridian.gateway.cli.read_password", lambda: password)
        assert main(["create-user", username, "--role", role]) == 0

    return create


@pytest.fixture
def fake_venue() -> FakeVenue:
    """The Venue that Simulator-routed Accounts trade on in `new_client`'s gateway."""
    return FakeVenue()


@pytest.fixture
def fake_binance() -> Iterator[FakeBinance]:
    """The Binance testnet that `start_gateway`'s gateway checks Venue credentials against."""
    with FakeBinance() as server:
        serving = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        serving.start()
        yield server
        server.shutdown()
        serving.join()


@pytest.fixture
def start_gateway(
    database: GatewayDatabaseUrls, fake_venue: FakeVenue, fake_binance: FakeBinance
) -> Callable[[], AbstractContextManager[Callable[[], TestClient]]]:
    """Run a gateway for the length of a `with`, giving what makes its HTTP clients.

    Each client has its own cookie jar. Start a second gateway after the first for a restart.
    """

    @contextmanager
    def start() -> Iterator[Callable[[], TestClient]]:
        app = create_app(
            GatewaySettings(database_url=database.app, master_key=MASTER_KEY),
            {Venue.SIMULATOR: fake_venue},
            binance_testnet=BinanceTestnet(fake_binance.url),
        )
        try:
            with TestClient(app) as running:
                fake_venue.portal = running.portal

                def new() -> TestClient:
                    # Over https because the session cookie is Secure.
                    client = TestClient(app, base_url=GATEWAY_URL)
                    # Requests must run on the event loop that the connection pool was opened on.
                    client.portal = running.portal
                    return client

                yield new
        finally:
            fake_venue.disconnect()

    return start


@pytest.fixture
def new_client(
    start_gateway: Callable[[], AbstractContextManager[Callable[[], TestClient]]],
) -> Iterator[Callable[[], TestClient]]:
    """Make HTTP clients of one running gateway, each with its own cookie jar."""
    with start_gateway() as new:
        yield new


@pytest.fixture
def signed_in(
    new_client: Callable[[], TestClient], create_user: Callable[..., None]
) -> Callable[[str], TestClient]:
    """Create a User and return a client holding their session cookie."""

    def sign_in(username: str) -> TestClient:
        create_user(username)
        client = new_client()
        response = client.post("/v1/sessions", json={"username": username, "password": PASSWORD})
        assert response.status_code == 201, response.text
        return client

    return sign_in


@pytest.fixture
def new_trader(signed_in: Callable[[str], TestClient]) -> Callable[[str], Trader]:
    def new(username: str) -> Trader:
        client = signed_in(username)
        account_id = client.post("/v1/accounts", json={"venue": "simulator"}).json()["id"]
        return Trader(client, account_id)

    return new


@pytest.fixture
def trader(new_trader: Callable[[str], Trader]) -> Trader:
    return new_trader("justin")


@pytest.fixture(scope="session")
def bus() -> Iterator[str]:
    """The address of a bus: a real one when given, else the Kafka client's built-in mock broker.

    The mock runs in this process but listens on localhost, so other processes can use it too.
    """
    if real := os.environ.get("MERIDIAN_TEST_BUS"):
        yield real
        return
    host = Producer({"bootstrap.servers": "ignored", "test.mock.num.brokers": 1})
    [broker] = host.list_topics(timeout=TIMEOUT_SECONDS).brokers.values()
    yield f"{broker.host}:{broker.port}"
    host.close()


@pytest.fixture
def consumer_database(postgres: PostgresCluster) -> str:
    """An empty database for a bus consumer, separate from the gateway's (ADR 0002)."""
    name = f"consumer_{uuid4().hex}"
    _create_database(postgres, name, template="template1")
    return postgres.url("postgres", name)
