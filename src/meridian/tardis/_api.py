"""Downloading one Binance raw day from Tardis.dev's HTTP API, without an API key.

https://docs.tardis.dev/api/http-api-reference#data-feeds-exchange. The day comes in ten-minute
slices, each kept as its own gzip file, so an interrupted download resumes where it stopped.
"""

import gzip
import http.client
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

TARDIS_API_URL = "https://api.tardis.dev/v1"
SYMBOLS = ("BTCUSDT", "ETHUSDT")

_CHANNELS = ("depth", "depthSnapshot", "trade")
_MINUTES_PER_DAY = 24 * 60
_MINUTES_PER_SLICE = 10
_PARALLEL_DOWNLOADS = 8
_TIMEOUT_SECONDS = 60
_MAX_ATTEMPTS = 5

logger = logging.getLogger(__name__)


class TardisError(Exception):
    """Tardis refused a request, or its data cannot be imported."""


def download_day(
    day: date,
    directory: Path,
    *,
    api_url: str = TARDIS_API_URL,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Path]:
    """Download the slices of day that directory does not hold yet; return all of them in order."""
    directory.mkdir(parents=True, exist_ok=True)
    offsets = range(0, _MINUTES_PER_DAY, _MINUTES_PER_SLICE)
    slices = {offset: directory / f"{offset:04d}.ndjson.gz" for offset in offsets}
    missing = {offset: path for offset, path in slices.items() if not path.exists()}
    logger.info("Downloading %d of %d slices to %s", len(missing), len(slices), directory)

    def download(offset: int) -> None:
        body = _fetch(_slice_url(api_url, day, offset), sleep)
        partial = missing[offset].with_suffix(".partial")
        with partial.open("wb") as file:
            file.write(body)
            file.flush()
            os.fsync(file.fileno())
        partial.replace(missing[offset])

    with ThreadPoolExecutor(_PARALLEL_DOWNLOADS) as pool:
        futures = [pool.submit(download, offset) for offset in missing]
        try:
            for future in futures:
                future.result()
        except BaseException:
            pool.shutdown(cancel_futures=True)
            raise
    return list(slices.values())


def _slice_url(api_url: str, day: date, offset: int) -> str:
    symbols = [symbol.lower() for symbol in SYMBOLS]
    query = urllib.parse.urlencode(
        {
            "from": day.isoformat(),
            "offset": offset,
            "sliceSize": _MINUTES_PER_SLICE,
            "filters": json.dumps([{"channel": name, "symbols": symbols} for name in _CHANNELS]),
        }
    )
    return f"{api_url}/data-feeds/binance?{query}"


def _fetch(url: str, sleep: Callable[[float], None]) -> bytes:
    """Return the gzip-compressed body, retrying with backoff whatever may pass by itself."""
    request = urllib.request.Request(url, headers={"Accept-Encoding": "gzip"})
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS) as response:
                body: bytes = response.read()
                is_gzip = response.headers.get("Content-Encoding") == "gzip"
                return body if is_gzip else gzip.compress(body)
        except urllib.error.HTTPError as error:
            if error.code != http.HTTPStatus.TOO_MANY_REQUESTS and error.code < 500:
                detail = error.read().decode(errors="replace")
                raise TardisError(f"Tardis answered {error.code}: {detail}") from error
            failure: Exception = error
        except (OSError, http.client.HTTPException) as error:
            failure = error
        if attempt < _MAX_ATTEMPTS:
            logger.warning("Retrying a Tardis download after: %s", failure)
            sleep(2.0**attempt)
    raise TardisError(f"Tardis download failed {_MAX_ATTEMPTS} times: {failure}") from failure
