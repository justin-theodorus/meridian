from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from meridian.gateway import _accounts, _api_keys, _sessions
from meridian.gateway._credentials import PasswordVerifier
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
    app.add_exception_handler(AccountNotFoundError, _account_not_found)
    app.include_router(_sessions.router)
    app.include_router(_accounts.router)
    app.include_router(_api_keys.router)
    app.add_api_route("/healthz", _health, include_in_schema=False)
    return app


async def _account_not_found(_: Request, __: Exception) -> JSONResponse:
    return JSONResponse({"detail": "Account not found"}, status.HTTP_404_NOT_FOUND)


async def _health() -> dict[str, str]:
    return {"status": "ok"}
