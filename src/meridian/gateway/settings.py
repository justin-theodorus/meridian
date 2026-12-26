import os
from dataclasses import dataclass, field
from typing import Self


class MissingSettingError(Exception):
    pass


def required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise MissingSettingError(f"{name} is not set")
    return value


@dataclass(frozen=True, slots=True)
class GatewaySettings:
    database_url: str = field(repr=False)
    """Connects as the `gateway_app` role, which row-level security applies to."""
    is_cookie_secure: bool = True
    """Turn off only to serve the dashboard over plain HTTP from a host other than localhost."""

    @classmethod
    def from_env(cls) -> Self:
        cookie_secure = os.environ.get("MERIDIAN_GATEWAY_COOKIE_SECURE", "true")
        if cookie_secure not in ("true", "false"):
            raise ValueError("MERIDIAN_GATEWAY_COOKIE_SECURE must be true or false")
        return cls(
            database_url=required_env("MERIDIAN_GATEWAY_DATABASE_URL"),
            is_cookie_secure=cookie_secure == "true",
        )
