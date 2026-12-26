"""The gateway's client of the Ledger's internal read API."""

import logging
from typing import Self
from uuid import UUID

import httpx
from pydantic import TypeAdapter, ValidationError

from meridian.ledger import AssetBalance, Position

TIMEOUT_SECONDS = 5.0

_BALANCES = TypeAdapter(list[AssetBalance])
_POSITIONS = TypeAdapter(list[Position])

logger = logging.getLogger(__name__)


class LedgerUnavailableError(Exception):
    """The Ledger gave no usable answer."""


class LedgerClient:
    """Reads any Account's books, so check first that the caller may address the Account."""

    def __init__(self, url: str) -> None:
        # Never through a proxy from the environment: the Ledger is on the internal network.
        self._http = httpx.AsyncClient(base_url=url, timeout=TIMEOUT_SECONDS, trust_env=False)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._http.aclose()

    async def balances(self, account_id: UUID) -> list[AssetBalance]:
        return await self._read(f"/accounts/{account_id}/balances", _BALANCES)

    async def positions(self, account_id: UUID) -> list[Position]:
        return await self._read(f"/accounts/{account_id}/positions", _POSITIONS)

    async def _read[T](self, path: str, answer: TypeAdapter[T]) -> T:
        try:
            response = await self._http.get(path)
            response.raise_for_status()
            return answer.validate_json(response.content)
        except httpx.HTTPStatusError as error:
            logger.warning("The Ledger answered %s with HTTP %d", path, error.response.status_code)
            raise LedgerUnavailableError from error
        except (httpx.HTTPError, ValidationError) as error:
            logger.warning("The Ledger gave no usable answer to %s: %s", path, type(error).__name__)
            raise LedgerUnavailableError from error
