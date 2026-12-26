"""The Binance spot testnet's REST API. Meridian never talks to Binance mainnet."""

import asyncio
import hashlib
import hmac
import logging
import time
from collections.abc import Mapping
from decimal import Decimal
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel, Field, ValidationError

from meridian.gateway.venue import VenueCredentials

TESTNET_URL = "https://testnet.binance.vision"
TIMEOUT_SECONDS = 10.0

# Invalid signature, unknown API key (which Binance does not document), malformed API key, and an
# API key that is refused or lacks the permission.
_CREDENTIAL_ERRORS = frozenset({-1022, -2008, -2014, -2015})

logger = logging.getLogger(__name__)


class CredentialsRefusedError(Exception):
    """The Venue does not accept these Venue credentials."""


class VenueUnavailableError(Exception):
    """The Venue gave no usable answer, which says nothing about the credentials."""


class _Balance(BaseModel):
    asset: str = Field(min_length=1)
    free: Decimal = Field(ge=0)
    locked: Decimal = Field(ge=0)


class _AccountInformation(BaseModel):
    balances: list[_Balance]


class _Error(BaseModel):
    code: int


class BinanceTestnet:
    def __init__(self, url: str = TESTNET_URL) -> None:
        self._url = url

    async def balances(self, credentials: VenueCredentials) -> dict[str, Decimal]:
        """Everything the Venue account holds per Asset, including what open orders lock."""
        content = await self._signed_get(
            "/api/v3/account", {"omitZeroBalances": "true"}, credentials
        )
        try:
            account = _AccountInformation.model_validate_json(content)
        except ValidationError:
            logger.error("The Binance testnet sent unusable account information")
            raise VenueUnavailableError from None
        totals = {balance.asset: balance.free + balance.locked for balance in account.balances}
        return {asset: total for asset, total in totals.items() if total}

    async def _signed_get(
        self, path: str, parameters: Mapping[str, str], credentials: VenueCredentials
    ) -> bytes:
        query = urlencode({**parameters, "timestamp": time.time_ns() // 1_000_000})
        signature = hmac.new(credentials.api_secret.encode(), query.encode(), hashlib.sha256)
        try:
            async with (
                asyncio.timeout(TIMEOUT_SECONDS),
                httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client,
            ):
                response = await client.get(
                    f"{self._url}{path}?{query}&signature={signature.hexdigest()}",
                    headers={"X-MBX-APIKEY": credentials.api_key},
                )
        except (httpx.HTTPError, TimeoutError) as error:
            logger.warning("The Binance testnet is unreachable: %s", type(error).__name__)
            raise VenueUnavailableError from None
        if response.status_code == httpx.codes.OK:
            return response.content
        code = _error_code(response.content)
        if code in _CREDENTIAL_ERRORS:
            raise CredentialsRefusedError
        logger.warning("The Binance testnet answered HTTP %d, code %s", response.status_code, code)
        raise VenueUnavailableError


def _error_code(content: bytes) -> int | None:
    try:
        return _Error.model_validate_json(content).code
    except ValidationError:
        return None
