"""Reconciliation: gathers a Venue's records and the gateway's Exposure for the Ledger to compare.

What is on its way between the Venue, the gateway and the Ledger looks like a difference for a
moment. So a comparison that finds any is made again before it counts.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status

from meridian.gateway._dependencies import Caller, Database
from meridian.gateway._exposure import read_exposures
from meridian.gateway._ledger_client import LedgerClient
from meridian.gateway._ledger_reads import Ledger
from meridian.gateway._rate_limit import SubmitLimiter, SubmitLimitExceededError
from meridian.gateway._venue_csv import (
    COLUMNS,
    MEDIA_TYPE,
    InvalidVenueRecordsError,
    parse_venue_records,
)
from meridian.gateway._venue_grants import latest_grant_time
from meridian.gateway.binance_testnet import CredentialsRefusedError, VenueUnavailableError
from meridian.gateway.database import Principal
from meridian.gateway.venue import Venue, VenueRecordKeeper, VenueResetPendingError
from meridian.ledger import NewReconciliation, Reconciliation, Source, VenueRecords

TRIES = 3
RETRY_SECONDS = 2.0
# About 10,000 fills. Each could end up as a difference that is kept for good.
MAX_CSV_BYTES = 1024 * 1024
# Every try reads the whole trade history, and Orders share the Venue's rate limit.
RUNS_AT_ONCE = 5
RUNS_WINDOW_SECONDS = 60

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/accounts/{account_id}/reconciliations", tags=["reconciliations"])


@dataclass(frozen=True, slots=True)
class _GatewayRecord:
    """What the gateway has recorded of the Account."""

    venue: Venue
    granted_at: datetime | None
    """When its latest Venue grant was given. None if it has none."""
    positions: dict[str, Decimal]


def _record_keepers(request: Request) -> Mapping[Venue, VenueRecordKeeper]:
    return cast(Mapping[Venue, VenueRecordKeeper], request.app.state.record_keepers)


def _limiter(request: Request) -> SubmitLimiter:
    return cast(SubmitLimiter, request.app.state.reconciliation_limiter)


_CSV_BODY = {
    "requestBody": {
        "description": "The Venue's records. Leave the body out to pull them from the Venue's API. "
        "The CSV has the columns " + ", ".join(COLUMNS) + ". A row with the record `balance` "
        "fills in asset and amount, and one with the record `fill` the others. Balances include "
        "what open Orders lock. Export it after the latest Venue reset.",
        "required": False,
        "content": {MEDIA_TYPE: {"schema": {"type": "string"}}},
    }
}


@router.post("", status_code=status.HTTP_201_CREATED, openapi_extra=_CSV_BODY)
async def run_reconciliation(
    account_id: UUID,
    request: Request,
    caller: Caller,
    database: Database,
    ledger: Ledger,
    record_keepers: Annotated[Mapping[Venue, VenueRecordKeeper], Depends(_record_keepers)],
    limiter: Annotated[SubmitLimiter, Depends(_limiter)],
) -> Reconciliation:
    """Compare the Ledger with the Venue's records, and the Exposure with the Ledger's positions.

    It covers the time since the Account's latest Venue grant. An Account that trades all the while
    can show fills that one side has yet to hear of; run it again once the Account is quiet.
    """
    record = await _read_record(database, caller, account_id)
    keeper = record_keepers.get(record.venue)
    if keeper is None or record.granted_at is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Only an Account on an external Venue can be reconciled"
        )
    uploaded = await _uploaded_records(request)
    try:
        limiter.count(account_id)
    except SubmitLimitExceededError as refusal:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many Reconciliations of this Account; try again later",
            headers={"Retry-After": str(refusal.retry_after_seconds)},
        ) from None

    async def read_venue() -> VenueRecords:
        if uploaded is None:
            return await keeper.records(account_id)
        try:
            await keeper.check_for_reset(account_id)
        except (VenueUnavailableError, CredentialsRefusedError) as error:
            # A CSV is of most use while the Venue's API is not.
            logger.warning(
                "Account %s: reconciling a CSV without knowing of a Venue reset (%s)",
                account_id,
                repr(error),
            )
        return uploaded

    async def read_record() -> _GatewayRecord:
        return await _read_record(database, caller, account_id)

    source: Source = "venue_api" if uploaded is None else "csv"
    return await _reconcile(ledger, account_id, source, read_venue, read_record)


@router.get("/{reconciliation_id}")
async def get_reconciliation(
    account_id: UUID, reconciliation_id: UUID, caller: Caller, database: Database, ledger: Ledger
) -> Reconciliation:
    async with database.account_transaction(caller, account_id):
        pass  # Refuses an Account that the caller may not address.
    report = await ledger.reconciliation(account_id, reconciliation_id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Reconciliation not found")
    return report


async def _reconcile(
    ledger: LedgerClient,
    account_id: UUID,
    source: Source,
    read_venue: Callable[[], Awaitable[VenueRecords]],
    read_record: Callable[[], Awaitable[_GatewayRecord]],
) -> Reconciliation:
    for tries_left in reversed(range(TRIES)):
        try:
            before = await read_record()
            venue = await read_venue()
            # Read last: the gateway may only now have heard of what the Venue just listed.
            record = await read_record()
            if record.granted_at is None or record.granted_at != before.granted_at:
                raise VenueResetPendingError
            report = await ledger.reconcile(
                account_id,
                NewReconciliation(
                    source=source,
                    period_started_at=record.granted_at,
                    venue=venue,
                    gateway_positions=record.positions,
                    keeps_differences=not tries_left,
                ),
            )
        except VenueResetPendingError:
            if not tries_left:
                raise
        else:
            if report is not None:
                return report
        await asyncio.sleep(RETRY_SECONDS)
    raise RuntimeError("the Ledger did not keep the last report")


async def _read_record(database: Database, caller: Principal, account_id: UUID) -> _GatewayRecord:
    async with database.account_transaction(caller, account_id, is_snapshot=True) as connection:
        cursor = await connection.execute("SELECT venue FROM accounts WHERE id = %s", (account_id,))
        account = await cursor.fetchone()
        if account is None:
            raise RuntimeError("the Account was not found in its own scope")
        exposures = await read_exposures(connection, account_id)
        return _GatewayRecord(
            venue=Venue(account["venue"]),
            granted_at=await latest_grant_time(connection, account_id),
            positions={each.symbol.value: each.position_qty for each in exposures},
        )


async def _uploaded_records(request: Request) -> VenueRecords | None:
    """The CSV in the body, or None if the request has no body."""
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_CSV_BYTES:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE, f"The CSV exceeds {MAX_CSV_BYTES} bytes"
            )
    if media_type != MEDIA_TYPE:
        if body:
            raise HTTPException(
                status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, f"The body must be {MEDIA_TYPE}"
            )
        return None
    try:
        # In a thread, because a large file takes a while.
        return await asyncio.to_thread(parse_venue_records, bytes(body))
    except InvalidVenueRecordsError as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, error.problems) from None
