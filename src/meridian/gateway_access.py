"""How a client of the gateway checks where it calls and with which API key."""

import re
from ipaddress import ip_address
from urllib.parse import urlsplit


def require_http_url(url: str) -> str:
    # Not echoed, because it may hold a password.
    refusal = ValueError("the gateway needs an http or https URL")
    try:
        parts = urlsplit(url)
        _ = parts.port  # Raises if it is no port.
    except ValueError:
        raise refusal from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise refusal
    return url


def require_api_key(api_key: str) -> str:
    # Checked here because websockets puts a header it refuses, key and all, into its error.
    if not re.fullmatch(r"[!-~]+", api_key):
        raise ValueError("the API key has a space, a line break or another unusual character")
    return api_key


def is_exposed(url: str) -> bool:
    """Whether others on the network could read what is sent there."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    try:
        is_local = ip_address(host).is_loopback
    except ValueError:
        is_local = host == "localhost"
    return parts.scheme == "http" and not is_local
