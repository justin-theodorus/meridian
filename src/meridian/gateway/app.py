from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from meridian.gateway import _accounts, _api_keys, _sessions
from meridian.gateway._credentials import (
    FAILED_SIGN_INS_WINDOW_SECONDS,
    PasswordVerifier,
    SignInThrottle,
    TooManySignInsError,
)
from meridian.gateway.database import AccountNotFoundError, GatewayDatabase
from meridian.gateway.settings import GatewaySettings


def create_app(settings: GatewaySettings | None = None) -> FastAPI:
    """Build the gateway, reading its settings from the environment unless they are given."""
    settings = settings or GatewaySettings.from_env()
    database = GatewayDatabase(settings.database_url)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await database.open()
        try:
            yield
        finally:
            await database.close()

    app = FastAPI(title="Meridian gateway", lifespan=lifespan)
    app.state.settings = settings
    app.state.database = database
    app.state.password_verifier = PasswordVerifier()
    app.state.sign_in_throttle = SignInThrottle()
    app.add_exception_handler(AccountNotFoundError, _account_not_found)
    app.add_exception_handler(TooManySignInsError, _too_many_sign_ins)
    app.add_exception_handler(RequestValidationError, _invalid_request)
    app.include_router(_sessions.router)
    app.include_router(_accounts.router)
    app.include_router(_api_keys.router)
    app.add_api_route("/healthz", _health, include_in_schema=False)
    return app


async def _account_not_found(_: Request, __: Exception) -> JSONResponse:
    return JSONResponse({"detail": "Account not found"}, status.HTTP_404_NOT_FOUND)


async def _too_many_sign_ins(_: Request, __: Exception) -> JSONResponse:
    return JSONResponse(
        {"detail": "Too many sign-in attempts; try again later"},
        status.HTTP_429_TOO_MANY_REQUESTS,
        headers={"Retry-After": str(int(FAILED_SIGN_INS_WINDOW_SECONDS))},
    )


async def _invalid_request(_: Request, error: Exception) -> JSONResponse:
    """Say what is wrong without FastAPI's default echo of the input, which may be a password."""
    if not isinstance(error, RequestValidationError):
        raise error
    detail = [{key: item[key] for key in ("type", "loc", "msg")} for item in error.errors()]
    return JSONResponse({"detail": detail}, status.HTTP_422_UNPROCESSABLE_CONTENT)


async def _health() -> dict[str, str]:
    return {"status": "ok"}
