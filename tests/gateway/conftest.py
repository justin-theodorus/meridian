"""Runs the gateway against a real Postgres, with one migrated database per test."""

import secrets
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from message_bus import mock_bus
from postgres_cluster import PostgresCluster
from tick_bus import send

from meridian.gateway import GatewaySettings, create_app
from meridian.gateway.binance_testnet import BinanceTestnet
from meridian.gateway.cli import main
from meridian.gateway.marks import MarkSource
from meridian.gateway.venue import Venue, VenueAdapter

from .fake_binance import FakeBinance
from .fake_marks import FakeMarks
from .fake_venue import FakeVenue
from .trader import Trader

PASSWORD = "correct horse battery staple"
GATEWAY_URL = "https://gateway.test"
MASTER_KEY = bytes(range(32))

type RunGateway = Callable[..., AbstractContextManager[list[Trader]]]


@dataclass(frozen=True)
class GatewayDatabaseUrls:
    owner: str
    app: str
    operator: str
    relay: str


def _urls(cluster: PostgresCluster, database: str) -> GatewayDatabaseUrls:
    return GatewayDatabaseUrls(
        owner=cluster.url("postgres", database),
        app=cluster.url("gateway_app", database),
        operator=cluster.url("gateway_operator", database),
        relay=cluster.url("gateway_relay", database),
    )


@pytest.fixture(scope="session")
def gateway_template(postgres: PostgresCluster) -> str:
    """The name of a migrated gateway database to copy."""
    name = "gateway_template"
    postgres.create_database(name)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("MERIDIAN_GATEWAY_OWNER_DATABASE_URL", _urls(postgres, name).owner)
        assert main(["migrate"]) == 0
    return name


@pytest.fixture
def database(postgres: PostgresCluster, gateway_template: str) -> GatewayDatabaseUrls:
    name = f"gateway_{uuid4().hex}"
    postgres.create_database(name, template=gateway_template)
    return _urls(postgres, name)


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
def fake_marks() -> FakeMarks:
    """The Mids of `new_client`'s gateway. It has none until a test sets one."""
    return FakeMarks()


@pytest.fixture
def mark_source(fake_marks: FakeMarks) -> MarkSource | None:
    """What replaces the ticks of `start_gateway`'s gateway. None takes them from its bus."""
    return fake_marks


@pytest.fixture
def fake_binance() -> Iterator[FakeBinance]:
    """The Binance testnet that Binance-routed Accounts trade on in `start_gateway`'s gateway."""
    # Unlike any other test's IDs, because all tests share one Ledger.
    with FakeBinance(first_id=secrets.randbelow(10**15) + 1) as server:
        yield server


@pytest.fixture
def binance_testnet(fake_binance: FakeBinance) -> BinanceTestnet:
    """The testnet client of `start_gateway`'s gateway."""
    return BinanceTestnet(fake_binance.url, fake_binance.websocket_url)


@pytest.fixture
def gateway_settings(database: GatewayDatabaseUrls) -> GatewaySettings:
    """The settings of `start_gateway`'s gateway. Override this fixture to change them."""
    return GatewaySettings(
        database_url=database.app, master_key=MASTER_KEY, ecb_rates_url="http://127.0.0.1:1"
    )


@pytest.fixture
def venues(fake_venue: FakeVenue) -> Mapping[Venue, VenueAdapter]:
    """The adapters that replace those of `start_gateway`'s gateway."""
    return {Venue.SIMULATOR: fake_venue}


@pytest.fixture
def start_gateway(
    gateway_settings: GatewaySettings,
    venues: Mapping[Venue, VenueAdapter],
    fake_venue: FakeVenue,
    binance_testnet: BinanceTestnet,
    mark_source: MarkSource | None,
) -> Callable[[], AbstractContextManager[Callable[[], TestClient]]]:
    """Run a gateway for the length of a `with`, giving what makes its HTTP clients.

    Each client has its own cookie jar. Start a second gateway after the first for a restart.
    """

    @contextmanager
    def start() -> Iterator[Callable[[], TestClient]]:
        app = create_app(
            gateway_settings,
            venues,
            binance_testnet=binance_testnet,
            mark_source=mark_source,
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
def run_gateway(
    start_gateway: Callable[[], AbstractContextManager[Callable[[], TestClient]]],
    create_user: Callable[..., None],
) -> RunGateway:
    """Run a gateway for one trader per username, who keeps their Account between gateways."""
    account_ids: dict[str, str] = {}

    def trader(client: TestClient, username: str) -> Trader:
        is_new = username not in account_ids
        if is_new:
            create_user(username)
        client.post("/v1/sessions", json={"username": username, "password": PASSWORD})
        if is_new:
            created = client.post("/v1/accounts", json={"venue": "simulator"})
            account_ids[username] = created.json()["id"]
        return Trader(client, account_ids[username])

    @contextmanager
    def run(*usernames: str) -> Iterator[list[Trader]]:
        with start_gateway() as new_client:
            yield [trader(new_client(), username) for username in usernames or ("justin",)]

    return run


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


@pytest.fixture
def tick_bus() -> Iterator[str]:
    """Each test needs a topic of its own, so none may share a bus."""
    with mock_bus() as address:
        send(address, b"creates the topic, so that a gateway need not wait for it")
        yield address


@pytest.fixture
def consumer_database(postgres: PostgresCluster) -> str:
    """An empty database for a bus consumer, separate from the gateway's (ADR 0002)."""
    name = f"consumer_{uuid4().hex}"
    postgres.create_database(name)
    return postgres.url("postgres", name)
