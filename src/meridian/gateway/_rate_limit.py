"""Limits how fast each Account may submit Orders, so that a runaway Bot cannot flood its Venue.

Other routes use the same limiter for what else one Account or User could overload.
"""

import time
from collections.abc import Callable
from uuid import UUID

_NS_PER_SECOND = 1_000_000_000


class SubmitLimitExceededError(Exception):
    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__(f"the submit limit allows the next one in {retry_after_seconds} s")
        self.retry_after_seconds = retry_after_seconds


class SubmitLimiter:
    """Allows each Account or User `limit` requests at once, refilled over `window_seconds`.

    It is kept in memory, so a restart forgets it and each gateway process counts separately.
    """

    def __init__(
        self, limit: int, window_seconds: int, clock: Callable[[], int] = time.monotonic_ns
    ) -> None:
        self._window_ns = window_seconds * _NS_PER_SECOND
        self._refill_ns = self._window_ns // limit
        self._clock = clock
        # When each Account or User will have its whole limit back.
        self._full_at_ns: dict[UUID, int] = {}

    def count(self, owner_id: UUID) -> None:
        """Count one request, or raise if the owner has none left. A refusal costs nothing."""
        now = self._clock()
        full_at = max(self._full_at_ns.get(owner_id, now), now) + self._refill_ns
        wait_ns = full_at - now - self._window_ns
        if wait_ns > 0:
            raise SubmitLimitExceededError(-(-wait_ns // _NS_PER_SECOND))
        self._full_at_ns[owner_id] = full_at
