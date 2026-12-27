"""The ECB's daily euro reference rates, used only to show balances in the Base currency.

https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates documents
them: units of each currency per euro, published around 16:00 CET on every working day except TARGET
closing days, and for information only.
"""

import asyncio
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Self
from xml.etree import ElementTree

import httpx

DAILY_RATES_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
BASE_CURRENCY = "SGD"
CURRENCIES = frozenset({BASE_CURRENCY, "USD", "IDR"})
REFRESH_AFTER = timedelta(hours=1)
RETRY_AFTER = timedelta(minutes=1)
"""After a failure, so that the ECB being down slows down one request a minute at most."""
OLD_AFTER = timedelta(days=5)
"""The longest wait for new rates in a normal year, from Maundy Thursday to Easter Tuesday."""

_TIMEOUT_SECONDS = 5.0
_MAX_BYTES = 64 * 1024
_CUBE = "{http://www.ecb.int/vocabulary/2002-08-01/eurofxref}Cube"
_RATE_PATTERN = r"[0-9]{1,10}(\.[0-9]{1,10})?"

logger = logging.getLogger(__name__)


class UnusableRatesError(Exception):
    """The ECB's answer is not a day's rates that include the Base currency."""


@dataclass(frozen=True, slots=True)
class ReferenceRates:
    published_on: date
    per_euro: Mapping[str, Decimal]
    """Always has the Base currency. Another currency is missing if the ECB gave no rate for it."""

    def is_old(self, today: date) -> bool:
        return today - self.published_on > OLD_AFTER


def _utc_now() -> datetime:
    return datetime.now(UTC)


class EcbRates:
    """Keeps the latest rates in memory and asks the ECB again only when someone needs them."""

    def __init__(self, url: str = DAILY_RATES_URL, now: Callable[[], datetime] = _utc_now) -> None:
        self._url = url
        self._now = now
        self._http = httpx.AsyncClient(timeout=_TIMEOUT_SECONDS)
        self._latest: ReferenceRates | None = None
        self._ask_again_at: datetime | None = None
        self._asking = asyncio.Lock()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._http.aclose()

    async def latest(self) -> ReferenceRates | None:
        """The last rates the ECB gave, or None if it has given none since the gateway started."""
        async with self._asking:
            if self._ask_again_at is None or self._now() >= self._ask_again_at:
                await self._refresh()
        return self._latest

    def today(self) -> date:
        return self._now().date()

    async def _refresh(self) -> None:
        try:
            async with asyncio.timeout(_TIMEOUT_SECONDS):
                self._latest = _parse(await self._download())
        except (httpx.HTTPError, TimeoutError, UnusableRatesError) as error:
            logger.warning("The ECB gave no usable rates: %s: %s", type(error).__name__, error)
            self._ask_again_at = self._now() + RETRY_AFTER
        else:
            self._ask_again_at = self._now() + REFRESH_AFTER

    async def _download(self) -> bytes:
        body = b""
        # Uncompressed, so that the limit holds for what is kept in memory.
        headers = {"Accept-Encoding": "identity"}
        async with self._http.stream("GET", self._url, headers=headers) as response:
            if response.status_code != httpx.codes.OK:
                raise UnusableRatesError(f"HTTP {response.status_code}")
            async for chunk in response.aiter_raw():
                body += chunk
                if len(body) > _MAX_BYTES:
                    raise UnusableRatesError("the answer is too long")
        return body


def _parse(document: bytes) -> ReferenceRates:
    try:
        day = ElementTree.fromstring(document).find(f"{_CUBE}/{_CUBE}[@time]")
        published_on = None if day is None else date.fromisoformat(day.attrib["time"])
    except (ElementTree.ParseError, LookupError, ValueError) as error:  # LookupError: encoding
        raise UnusableRatesError("the answer is not the documented XML") from error
    if day is None or published_on is None:
        raise UnusableRatesError("the answer has no dated rates")
    per_euro = {
        currency: rate
        for cube in day.iterfind(_CUBE)
        if (currency := cube.get("currency")) in CURRENCIES
        and (rate := _parse_rate(cube.get("rate", ""))) is not None
    }
    if BASE_CURRENCY not in per_euro:
        raise UnusableRatesError(f"the answer has no rate for {BASE_CURRENCY}")
    return ReferenceRates(published_on, per_euro)


def _parse_rate(text: str) -> Decimal | None:
    if not re.fullmatch(_RATE_PATTERN, text):
        return None
    return Decimal(text) or None
