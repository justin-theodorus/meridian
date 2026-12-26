"""The gateway's client of the Ledger's internal API."""

import logging
from typing import Any, Self
from uuid import UUID

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError

from meridian.gateway.venue import VenueResetPendingError
from meridian.ledger import (
    AssetBalance,
    CashMovement,
    FxConversion,
    NewCashMovement,
    NewFxConversion,
    NewReconciliation,
    Position,
    Reconciliation,
)

TIMEOUT_SECONDS = 5.0
RECONCILE_TIMEOUT_SECONDS = 30.0

_BALANCES = TypeAdapter(list[AssetBalance])
_POSITIONS = TypeAdapter(list[Position])
_CASH_MOVEMENT = TypeAdapter(CashMovement)
_FX_CONVERSION = TypeAdapter(FxConversion)
_RECONCILIATION = TypeAdapter(Reconciliation)
_NEW_RECONCILIATION: TypeAdapter[Reconciliation | None] = TypeAdapter(Reconciliation | None)

logger = logging.getLogger(__name__)


class LedgerUnavailableError(Exception):
    """The Ledger gave no usable answer."""


class LedgerRefusedError(Exception):
    """The Ledger did not book what the User recorded. The message says why, for the User."""


class LedgerClient:
    """Reads and writes any Account's books. Check first that the caller may address the Account."""

    def __init__(self, url: str) -> None:
        # Never through a proxy from the environment: the Ledger is on the internal network.
        self._http = httpx.AsyncClient(base_url=url, timeout=TIMEOUT_SECONDS, trust_env=False)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._http.aclose()

    async def balances(self, account_id: UUID) -> list[AssetBalance]:
        return self._parse(await self._get(f"/accounts/{account_id}/balances"), _BALANCES)

    async def positions(self, account_id: UUID) -> list[Position]:
        return self._parse(await self._get(f"/accounts/{account_id}/positions"), _POSITIONS)

    async def record_cash_movement(self, account_id: UUID, new: NewCashMovement) -> CashMovement:
        return await self._record(f"/accounts/{account_id}/cash-movements", new, _CASH_MOVEMENT)

    async def record_fx_conversion(self, account_id: UUID, new: NewFxConversion) -> FxConversion:
        return await self._record(f"/accounts/{account_id}/fx-conversions", new, _FX_CONVERSION)

    async def _record[T](self, path: str, new: BaseModel, answer: TypeAdapter[T]) -> T:
        response = await self._post(path, new)
        if response.status_code == httpx.codes.CONFLICT:
            raise LedgerRefusedError(response.json()["detail"])
        return self._parse(response, answer)

    async def reconcile(self, account_id: UUID, new: NewReconciliation) -> Reconciliation | None:
        """None means there are differences, which were not to be kept."""
        response = await self._post(
            f"/accounts/{account_id}/reconciliations", new, timeout=RECONCILE_TIMEOUT_SECONDS
        )
        if response.status_code == httpx.codes.CONFLICT:
            raise VenueResetPendingError
        return self._parse(response, _NEW_RECONCILIATION)

    async def reconciliation(
        self, account_id: UUID, reconciliation_id: UUID
    ) -> Reconciliation | None:
        response = await self._get(f"/accounts/{account_id}/reconciliations/{reconciliation_id}")
        if response.status_code == httpx.codes.NOT_FOUND:
            return None
        return self._parse(response, _RECONCILIATION)

    async def _get(self, path: str) -> httpx.Response:
        return await self._send("GET", path)

    async def _post(
        self, path: str, body: BaseModel, *, timeout: float = TIMEOUT_SECONDS
    ) -> httpx.Response:
        return await self._send(
            "POST",
            path,
            content=body.model_dump_json(),
            headers={"Content-Type": "application/json"},
            timeout=timeout,
        )

    async def _send(self, method: str, path: str, **options: Any) -> httpx.Response:
        try:
            return await self._http.request(method, path, **options)
        except httpx.HTTPError as error:
            logger.warning("The Ledger did not answer %s: %s", path, type(error).__name__)
            raise LedgerUnavailableError from error

    def _parse[T](self, response: httpx.Response, answer: TypeAdapter[T]) -> T:
        path = response.request.url.path
        if not response.is_success:
            logger.warning("The Ledger answered %s with HTTP %d", path, response.status_code)
            raise LedgerUnavailableError
        try:
            return answer.validate_json(response.content)
        except ValidationError as error:
            logger.warning("The Ledger gave no usable answer to %s", path)
            raise LedgerUnavailableError from error
