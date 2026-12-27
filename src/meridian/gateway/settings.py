import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self
from urllib.parse import urlsplit

from meridian.environment import required_env
from meridian.gateway.ecb import DAILY_RATES_URL

DEFAULT_SUBMIT_LIMIT = 100
DEFAULT_SUBMIT_WINDOW_SECONDS = 10
DEFAULT_CREDENTIAL_CHECK_LIMIT = 10
DEFAULT_CREDENTIAL_CHECK_WINDOW_SECONDS = 60
_MAX_POSITIVE_INT = 1_000_000
DEFAULT_LEDGER_URL = "http://127.0.0.1:8200"


def _key_from_env(name: str) -> bytes:
    value = required_env(name)
    if not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise ValueError(f"{name} must be 64 hexadecimal digits")
    return bytes.fromhex(value)


def _positive_int_from_env(name: str, default: int) -> int:
    value = os.environ.get(name, str(default))
    if not re.fullmatch(r"[0-9]{1,7}", value) or not 1 <= int(value) <= _MAX_POSITIVE_INT:
        raise ValueError(f"{name} must be a whole number from 1 to {_MAX_POSITIVE_INT}")
    return int(value)


def _optional_url_from_env(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return None
    url = urlsplit(value)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError(f"{name} must be an http or https URL")
    return value


@dataclass(frozen=True, slots=True)
class GatewaySettings:
    database_url: str = field(repr=False)
    """Connects as the `gateway_app` role, which row-level security applies to."""
    master_key: bytes = field(repr=False)
    """Encrypts every Account's Venue credentials, which are lost without it."""
    is_cookie_secure: bool = True
    """Turn off only to serve the dashboard over plain HTTP from a host other than localhost."""
    submit_limit: int = DEFAULT_SUBMIT_LIMIT
    """How many Orders each Account may submit at once, refilled evenly over the window."""
    submit_window_seconds: int = DEFAULT_SUBMIT_WINDOW_SECONDS
    credential_check_limit: int = DEFAULT_CREDENTIAL_CHECK_LIMIT
    """How many times each User may have Venue credentials checked at once, refilled evenly over the
    window. Every check takes from the request limit that all Accounts on that Venue share."""
    credential_check_window_seconds: int = DEFAULT_CREDENTIAL_CHECK_WINDOW_SECONDS
    ledger_url: str = DEFAULT_LEDGER_URL
    """The Ledger's internal API."""
    ecb_rates_url: str = DAILY_RATES_URL
    """The ECB's daily reference rates, for the combined balances only."""
    simulator_url: str | None = None
    """The live Simulator, reached directly (ADR 0011). Without it, submits and cancels for
    Simulator-routed Accounts are refused."""
    kafka_bootstrap_servers: str | None = None
    """The bus that ticks come from. Without it there is no Mid and no market stream."""
    dashboard_directory: Path | None = None
    """The dashboard's build. Without it the gateway serves only its API."""

    @classmethod
    def from_env(cls) -> Self:
        cookie_secure = os.environ.get("MERIDIAN_GATEWAY_COOKIE_SECURE", "true")
        if cookie_secure not in ("true", "false"):
            raise ValueError("MERIDIAN_GATEWAY_COOKIE_SECURE must be true or false")
        dashboard_directory = os.environ.get("MERIDIAN_GATEWAY_DASHBOARD_DIR")
        return cls(
            database_url=required_env("MERIDIAN_GATEWAY_DATABASE_URL"),
            master_key=_key_from_env("MERIDIAN_GATEWAY_MASTER_KEY"),
            is_cookie_secure=cookie_secure == "true",
            submit_limit=_positive_int_from_env(
                "MERIDIAN_GATEWAY_SUBMIT_LIMIT", DEFAULT_SUBMIT_LIMIT
            ),
            submit_window_seconds=_positive_int_from_env(
                "MERIDIAN_GATEWAY_SUBMIT_WINDOW_SECONDS", DEFAULT_SUBMIT_WINDOW_SECONDS
            ),
            credential_check_limit=_positive_int_from_env(
                "MERIDIAN_GATEWAY_CREDENTIAL_CHECK_LIMIT", DEFAULT_CREDENTIAL_CHECK_LIMIT
            ),
            credential_check_window_seconds=_positive_int_from_env(
                "MERIDIAN_GATEWAY_CREDENTIAL_CHECK_WINDOW_SECONDS",
                DEFAULT_CREDENTIAL_CHECK_WINDOW_SECONDS,
            ),
            ledger_url=os.environ.get("MERIDIAN_LEDGER_URL", DEFAULT_LEDGER_URL),
            ecb_rates_url=_optional_url_from_env("MERIDIAN_ECB_RATES_URL") or DAILY_RATES_URL,
            simulator_url=_optional_url_from_env("MERIDIAN_SIMULATOR_URL"),
            kafka_bootstrap_servers=os.environ.get("MERIDIAN_KAFKA_BOOTSTRAP_SERVERS") or None,
            dashboard_directory=Path(dashboard_directory) if dashboard_directory else None,
        )
