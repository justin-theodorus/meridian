from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, nullcontext

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from meridian.gateway import (
    _accounts,
    _api_keys,
    _backtests,
    _combined_balances,
    _funding,
    _kill_switch,
    _ledger_reads,
    _market,
    _orders,
    _reconciliations,
    _risk,
    _sessions,
    _stream,
)
from meridian.gateway._account_reader import AccountReader
from meridian.gateway._binance_route import BinanceRoute
from meridian.gateway._credentials import (
    FAILED_SIGN_INS_WINDOW_SECONDS,
    PasswordVerifier,
    SignInThrottle,
    TooManySignInsError,
)
from meridian.gateway._dashboard import serve_dashboard
from meridian.gateway._kill_switch import OpenOrderCanceler
from meridian.gateway._kill_switch_state import KillSwitchEngagedError
from meridian.gateway._ledger_client import LedgerClient, LedgerRefusedError, LedgerUnavailableError
from meridian.gateway._order_router import OrderRouter, VenueNotConnectedError
from meridian.gateway._order_status import IllegalTransitionError
from meridian.gateway._rate_limit import SubmitLimiter, SubmitLimitExceededError
from meridian.gateway._submit_gate import SubmitGate
from meridian.gateway._ticks import TickFeed
from meridian.gateway._vault import CredentialVault
from meridian.gateway._venue_cursors import SavedCursor
from meridian.gateway.binance_testnet import (
    BinanceTestnet,
    CredentialsRefusedError,
    VenueUnavailableError,
)
from meridian.gateway.database import AccountNotFoundError, GatewayDatabase
from meridian.gateway.ecb import EcbRates
from meridian.gateway.marks import MarkSource, NoMarks
from meridian.gateway.settings import GatewaySettings
from meridian.gateway.simulator_venue import SimulatorVenue
from meridian.gateway.venue import Venue, VenueAdapter, VenueRecordKeeper, VenueResetPendingError
from meridian.telemetry import FASTAPI_TELEMETRY_OFF, HttpTelemetry, telemetry


def create_app(
    settings: GatewaySettings | None = None,
    venues: Mapping[Venue, VenueAdapter] | None = None,
    binance_testnet: BinanceTestnet | None = None,
    mark_source: MarkSource | None = None,
    ecb_rates: EcbRates | None = None,
) -> FastAPI:
    """Build the gateway, reading its settings from the environment unless they are given.

    Submits for an Account whose Venue has no adapter are refused. The Binance testnet always has
    one, and the Simulator has one if the settings say where it is. `venues` adds to these or
    replaces them. `binance_testnet` replaces the client of the real testnet.
    `mark_source` gives the Mids that risk limits are checked at, instead of the ticks on the bus.
    `ecb_rates` replaces the client of the ECB at the settings' address.
    """
    settings = settings or GatewaySettings.from_env()
    database = GatewayDatabase(settings.database_url)
    vault = CredentialVault(settings.master_key)
    binance_testnet = binance_testnet or BinanceTestnet()
    binance_route = BinanceRoute(binance_testnet, AccountReader(database, vault))
    simulator = (
        SimulatorVenue(settings.simulator_url, SavedCursor(database, Venue.SIMULATOR))
        if settings.simulator_url
        else None
    )
    adapters: dict[Venue, VenueAdapter] = {Venue.BINANCE_TESTNET: binance_route}
    if simulator is not None:
        adapters[Venue.SIMULATOR] = simulator
    record_keepers: dict[Venue, VenueRecordKeeper] = {Venue.BINANCE_TESTNET: binance_route}
    ledger = LedgerClient(settings.ledger_url)
    ecb_rates = ecb_rates or EcbRates(settings.ecb_rates_url)
    bus = settings.kafka_bootstrap_servers
    tick_feed = None if bus is None else TickFeed(bus)
    marks = mark_source or tick_feed or NoMarks()
    order_router = OrderRouter(database, {**adapters, **(venues or {})}, marks)
    open_order_canceler = OpenOrderCanceler(database, order_router)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await database.open()
        try:
            with telemetry("gateway"):
                async with (
                    ledger,
                    ecb_rates,
                    simulator or nullcontext(),
                    nullcontext() if tick_feed is None else tick_feed.running(),
                    open_order_canceler.running(),
                    order_router.running(),
                ):
                    yield
        finally:
            await database.close()

    app = FastAPI(title="Meridian gateway", lifespan=lifespan, telemetry=FASTAPI_TELEMETRY_OFF)
    app.add_middleware(HttpTelemetry)
    app.state.settings = settings
    app.state.database = database
    app.state.order_router = order_router
    app.state.open_order_canceler = open_order_canceler
    app.state.submit_limiter = SubmitLimiter(settings.submit_limit, settings.submit_window_seconds)
    app.state.credential_check_limiter = SubmitLimiter(
        settings.credential_check_limit, settings.credential_check_window_seconds
    )
    app.state.ledger = ledger
    app.state.ecb_rates = ecb_rates
    app.state.record_keepers = record_keepers
    app.state.funding_limiter = SubmitLimiter(
        _funding.RECORDS_AT_ONCE, _funding.RECORDS_WINDOW_SECONDS
    )
    app.state.reconciliation_limiter = SubmitLimiter(
        _reconciliations.RUNS_AT_ONCE, _reconciliations.RUNS_WINDOW_SECONDS
    )
    app.state.backtest_limiter = SubmitLimiter(
        _backtests.REGISTRATIONS_AT_ONCE, _backtests.REGISTRATIONS_WINDOW_SECONDS
    )
    app.state.credential_vault = vault
    app.state.binance_testnet = binance_testnet
    app.state.mark_source = marks
    app.state.tick_feed = tick_feed
    app.state.password_verifier = PasswordVerifier()
    app.state.sign_in_throttle = SignInThrottle()
    app.add_exception_handler(AccountNotFoundError, _account_not_found)
    app.add_exception_handler(TooManySignInsError, _too_many_sign_ins)
    app.add_exception_handler(SubmitLimitExceededError, _submit_limit_exceeded)
    app.add_exception_handler(KillSwitchEngagedError, _kill_switch_engaged)
    app.add_exception_handler(VenueNotConnectedError, _venue_not_connected)
    app.add_exception_handler(CredentialsRefusedError, _credentials_refused)
    app.add_exception_handler(VenueUnavailableError, _venue_unavailable)
    app.add_exception_handler(VenueResetPendingError, _venue_reset_pending)
    app.add_exception_handler(LedgerUnavailableError, _ledger_unavailable)
    app.add_exception_handler(LedgerRefusedError, _ledger_refused)
    app.add_exception_handler(IllegalTransitionError, _illegal_transition)
    app.add_exception_handler(RequestValidationError, _invalid_request)
    app.include_router(_sessions.router)
    app.include_router(_accounts.router)
    app.include_router(_api_keys.router)
    app.include_router(_orders.router)
    app.include_router(_ledger_reads.router)
    app.include_router(_combined_balances.router)
    app.include_router(_funding.router)
    app.include_router(_reconciliations.router)
    app.include_router(_risk.router)
    app.include_router(_stream.router)
    app.include_router(_kill_switch.router)
    app.include_router(_market.router)
    app.include_router(_backtests.router)
    app.add_api_route("/healthz", _health, include_in_schema=False)
    if settings.dashboard_directory is not None:
        serve_dashboard(app, settings.dashboard_directory)
    # Added last, so that it runs first and a refusal costs as little as possible.
    app.add_middleware(
        SubmitGate,
        submit_path=_orders.router.prefix,
        seconds_behind=order_router.seconds_behind,
    )
    return app


async def _account_not_found(_: Request, __: Exception) -> JSONResponse:
    return JSONResponse({"detail": "Account not found"}, status.HTTP_404_NOT_FOUND)


async def _too_many_sign_ins(_: Request, __: Exception) -> JSONResponse:
    return JSONResponse(
        {"detail": "Too many sign-in attempts; try again later"},
        status.HTTP_429_TOO_MANY_REQUESTS,
        headers={"Retry-After": str(int(FAILED_SIGN_INS_WINDOW_SECONDS))},
    )


async def _submit_limit_exceeded(_: Request, error: Exception) -> JSONResponse:
    if not isinstance(error, SubmitLimitExceededError):
        raise error
    return JSONResponse(
        {"detail": "Too many submits for this Account; try again later"},
        status.HTTP_429_TOO_MANY_REQUESTS,
        headers={"Retry-After": str(error.retry_after_seconds)},
    )


async def _kill_switch_engaged(_: Request, __: Exception) -> JSONResponse:
    return JSONResponse(
        {"detail": "A Kill switch is engaged, so no new Orders are taken"}, status.HTTP_423_LOCKED
    )


async def _venue_not_connected(_: Request, __: Exception) -> JSONResponse:
    return JSONResponse(
        {"detail": "The Account's Venue is not connected"}, status.HTTP_503_SERVICE_UNAVAILABLE
    )


async def _credentials_refused(_: Request, __: Exception) -> JSONResponse:
    return JSONResponse(
        {"detail": "The Venue refused these credentials"}, status.HTTP_422_UNPROCESSABLE_CONTENT
    )


async def _venue_unavailable(_: Request, __: Exception) -> JSONResponse:
    return JSONResponse(
        {"detail": "The Venue is not answering; try again later"},
        status.HTTP_503_SERVICE_UNAVAILABLE,
    )


async def _venue_reset_pending(_: Request, __: Exception) -> JSONResponse:
    return JSONResponse(
        {
            "detail": "The Account's latest Venue grant or Venue reset is not booked yet; "
            "try again later"
        },
        status.HTTP_503_SERVICE_UNAVAILABLE,
    )


async def _ledger_refused(_: Request, refusal: Exception) -> JSONResponse:
    return JSONResponse({"detail": str(refusal)}, status.HTTP_409_CONFLICT)


async def _ledger_unavailable(_: Request, __: Exception) -> JSONResponse:
    return JSONResponse(
        {"detail": "The Ledger is not answering; try again later"},
        status.HTTP_503_SERVICE_UNAVAILABLE,
    )


async def _illegal_transition(_: Request, error: Exception) -> JSONResponse:
    return JSONResponse({"detail": str(error)}, status.HTTP_409_CONFLICT)


async def _invalid_request(_: Request, error: Exception) -> JSONResponse:
    """Say what is wrong without FastAPI's default echo of the input, which may be a secret."""
    if not isinstance(error, RequestValidationError):
        raise error
    detail = [
        {
            "type": item["type"],
            # The name of an unknown field is input too.
            "loc": item["loc"][:-1] if item["type"] == "extra_forbidden" else item["loc"],
            "msg": item["msg"],
        }
        for item in error.errors()
    ]
    return JSONResponse({"detail": detail}, status.HTTP_422_UNPROCESSABLE_CONTENT)


async def _health() -> dict[str, str]:
    return {"status": "ok"}
