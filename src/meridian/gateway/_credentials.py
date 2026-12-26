"""Passwords, and the random tokens used as session cookies and API keys."""

import hashlib
import secrets
import time
from collections import Counter
from collections.abc import Callable

from anyio import CapacityLimiter, to_thread
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 256
USERNAME_PATTERN = r"^[a-z0-9][a-z0-9_.-]{0,62}$"

API_KEY_MARKER = "mrd_"
API_KEY_PREFIX_LENGTH = len(API_KEY_MARKER) + 8
TOKEN_BYTES = 32
# Each argon2 check takes 64 MiB, so this bounds what a burst of sign-ins can use.
MAX_CONCURRENT_PASSWORD_CHECKS = 4
MAX_WAITING_PASSWORD_CHECKS = 16

MAX_FAILED_SIGN_INS = 10
FAILED_SIGN_INS_WINDOW_SECONDS = 60.0

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


class TooManySignInsError(Exception):
    pass


class PasswordVerifier:
    def __init__(self) -> None:
        self._limiter = CapacityLimiter(MAX_CONCURRENT_PASSWORD_CHECKS)
        # Checked for unknown usernames, so response time does not reveal which ones exist.
        self._decoy_hash = hash_password(new_token())

    async def is_correct(self, password: str, password_hash: str | None) -> bool:
        if self._limiter.statistics().tasks_waiting >= MAX_WAITING_PASSWORD_CHECKS:
            raise TooManySignInsError
        is_match = await to_thread.run_sync(
            _matches, password_hash or self._decoy_hash, password, limiter=self._limiter
        )
        return is_match and password_hash is not None


def _matches(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, UnicodeEncodeError):
        # JSON can carry lone surrogates, which no stored password contains.
        return False


class SignInThrottle:
    """Limits password guessing per username, in windows of fixed length.

    It is kept in memory, so a restart forgets it and each gateway process counts separately.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._window_started_at = clock()
        self._attempts: Counter[str] = Counter()

    def begin(self, username: str) -> None:
        """Count an attempt before its password is checked, so parallel guesses count too."""
        now = self._clock()
        if now - self._window_started_at >= FAILED_SIGN_INS_WINDOW_SECONDS:
            self._window_started_at = now
            self._attempts.clear()
        if self._attempts[username] >= MAX_FAILED_SIGN_INS:
            raise TooManySignInsError
        self._attempts[username] += 1

    def succeeded(self, username: str) -> None:
        self._attempts.pop(username, None)


def new_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def new_api_key() -> str:
    return API_KEY_MARKER + new_token()


def hash_token(token: str) -> bytes:
    # A fast hash is enough: tokens are 256 random bits, so they cannot be guessed offline.
    return hashlib.sha256(token.encode()).digest()
