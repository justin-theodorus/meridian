"""Settings that Meridian's services read from environment variables."""

import os


class MissingSettingError(Exception):
    pass


def required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise MissingSettingError(f"{name} is not set")
    return value
