"""The Ledger's internal API: reading the books, funding Accounts, and Reconciliation.

Its only caller is the gateway, which decides who may do what. It has no authentication, so never
publish its port.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, cast
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, status
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

from meridian.environment import required_env
from meridian.ledger._scope import refuse_role_that_escapes_isolation
from meridian.ledger.books import AssetBalance, Position, read_balances, read_positions
from meridian.ledger.funding import (
    CashMovement,
    FxConversion,
    NewCashMovement,
    NewFxConversion,
    RecordRefusedError,
    record_cash_movement,
    record_fx_conversion,
)
from meridian.ledger.reconciliation import (
    NewReconciliation,
    PeriodNotBookedError,
    Reconciliation,
    read_reconciliation,
    reconcile,
)
from meridian.telemetry import FASTAPI_TELEMETRY_OFF, HttpTelemetry, telemetry

# Shorter than the gateway waits for an answer.
CONNECTION_TIMEOUT_SECONDS = 3.0
# Only the transactions of `funding` and `reconciliation` ask to write.
SESSION_OPTIONS = "-c default_transaction_read_only=on -c statement_timeout=5s"

router = APIRouter(prefix="/accounts/{account_id}")


def create_app(database_url: str | None = None) -> FastAPI:
    """Build the internal API, on MERIDIAN_LEDGER_DATABASE_URL unless a database is given."""
    pool = ConnectionPool(
        database_url or required_env("MERIDIAN_LEDGER_DATABASE_URL"),
        connection_class=psycopg.Connection[DictRow],
        kwargs={"row_factory": dict_row, "options": SESSION_OPTIONS},
        check=ConnectionPool.check_connection,
        timeout=CONNECTION_TIMEOUT_SECONDS,
        open=False,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        with telemetry("ledger-api"), pool:
            pool.wait()
            with pool.connection() as connection:
                refuse_role_that_escapes_isolation(connection)
            yield

    app = FastAPI(title="Meridian Ledger", lifespan=lifespan, telemetry=FASTAPI_TELEMETRY_OFF)
    app.add_middleware(HttpTelemetry)
    app.state.pool = pool
    app.include_router(router)
    app.add_api_route("/healthz", _health, include_in_schema=False)
    return app


def _pool(request: Request) -> ConnectionPool[psycopg.Connection[DictRow]]:
    return cast(ConnectionPool[psycopg.Connection[DictRow]], request.app.state.pool)


# Not a connection: one taken in a dependency is held while its route waits for a thread, and a
# burst of reads then stalls with every thread waiting for a connection.
Pool = Annotated[ConnectionPool[psycopg.Connection[DictRow]], Depends(_pool)]


@router.get("/balances")
def get_balances(account_id: UUID, pool: Pool) -> list[AssetBalance]:
    with pool.connection() as connection:
        return read_balances(connection, account_id)


@router.get("/positions")
def get_positions(account_id: UUID, pool: Pool) -> list[Position]:
    with pool.connection() as connection:
        return read_positions(connection, account_id)


@router.post("/cash-movements")
def post_cash_movement(account_id: UUID, new: NewCashMovement, pool: Pool) -> CashMovement:
    try:
        with pool.connection() as connection:
            return record_cash_movement(connection, account_id, new)
    except RecordRefusedError as refusal:
        raise HTTPException(status.HTTP_409_CONFLICT, str(refusal)) from None


@router.post("/fx-conversions")
def post_fx_conversion(account_id: UUID, new: NewFxConversion, pool: Pool) -> FxConversion:
    try:
        with pool.connection() as connection:
            return record_fx_conversion(connection, account_id, new)
    except RecordRefusedError as refusal:
        raise HTTPException(status.HTTP_409_CONFLICT, str(refusal)) from None


@router.post("/reconciliations")
def post_reconciliation(
    account_id: UUID, new: NewReconciliation, pool: Pool
) -> Reconciliation | None:
    try:
        with pool.connection() as connection:
            return reconcile(connection, account_id, new)
    except PeriodNotBookedError:
        raise HTTPException(status.HTTP_409_CONFLICT, "The period is not booked") from None


@router.get("/reconciliations/{reconciliation_id}")
def get_reconciliation(account_id: UUID, reconciliation_id: UUID, pool: Pool) -> Reconciliation:
    with pool.connection() as connection:
        found = read_reconciliation(connection, account_id, reconciliation_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Reconciliation not found")
    return found


async def _health() -> dict[str, str]:
    return {"status": "ok"}
