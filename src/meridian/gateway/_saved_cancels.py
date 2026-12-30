"""When to pass on again each saved cancel request whose Order has not ended yet.

In memory only: a restarted gateway reads the Orders in PENDING_CANCEL from its database.
"""

import time
from collections import Counter
from collections.abc import Container
from dataclasses import dataclass, replace
from uuid import UUID

from meridian.gateway.venue import Symbol, Venue, VenueOrderRef

FIRST_REPEAT_SECONDS = 5.0
"""Doubles with each attempt, up to the longest."""
LONGEST_REPEAT_SECONDS = 30.0
UNKNOWN_ANSWERS = 3
"""How often in a row a Venue may say that it has no such open Order before the repeats stop. More
than once, because a cancel can overtake its Order's submit."""
_MAX_DOUBLINGS = 10
"""Far past the longest repeat, and keeps the number small."""


@dataclass(frozen=True, slots=True)
class OpenOrderRef:
    """What it takes to cancel an open Order at its Venue."""

    ref: VenueOrderRef
    symbol: Symbol


@dataclass(frozen=True, slots=True)
class _SavedCancel:
    venue: Venue
    symbol: Symbol
    due_at: float
    attempts: int = 0
    unknown_answers: int = 0
    is_under_way: bool = False
    is_wanted_again: bool = False
    """Asked for during an attempt, which may have reached the Venue before the Order did."""


class SavedCancels:
    def __init__(self) -> None:
        self._cancels: dict[VenueOrderRef, _SavedCancel] = {}

    def __contains__(self, ref: VenueOrderRef) -> bool:
        return ref in self._cancels

    def expect(
        self, venue: Venue, ref: VenueOrderRef, symbol: Symbol, *, is_due: bool = False
    ) -> None:
        """Make sure that a cancel is passed on, at once if `is_due`. A known one stays as it is."""
        due_at = time.monotonic() + (0 if is_due else FIRST_REPEAT_SECONDS)
        self._cancels.setdefault(ref, _SavedCancel(venue, symbol, due_at))

    def begin(self, venue: Venue, ref: VenueOrderRef, symbol: Symbol) -> bool:
        """Start an attempt, which `finish` ends. False if one is under way, and then the next is
        due as soon as that one ends."""
        self.expect(venue, ref, symbol)
        cancel = self._cancels[ref]
        if cancel.is_under_way:
            self._cancels[ref] = replace(cancel, is_wanted_again=True)
            return False
        self._cancels[ref] = replace(cancel, is_under_way=True, is_wanted_again=False)
        return True

    def finish(self, ref: VenueOrderRef, *, is_unknown: bool = False) -> bool:
        """End an attempt. False if the Venue has said too often that no such Order is open."""
        cancel = self._cancels.get(ref)
        if cancel is None:
            return True  # The Order ended meanwhile.
        if cancel.is_wanted_again:
            self._cancels[ref] = replace(
                cancel, due_at=time.monotonic(), unknown_answers=0, is_under_way=False
            )
            return True
        unknown_answers = cancel.unknown_answers + 1 if is_unknown else 0
        is_given_up = unknown_answers >= UNKNOWN_ANSWERS
        delay = min(FIRST_REPEAT_SECONDS * 2**cancel.attempts, LONGEST_REPEAT_SECONDS)
        self._cancels[ref] = replace(
            cancel,
            # Kept when given up, so that an engaged Kill switch does not start over.
            due_at=float("inf") if is_given_up else time.monotonic() + delay,
            attempts=min(cancel.attempts + 1, _MAX_DOUBLINGS),
            unknown_answers=unknown_answers,
            is_under_way=False,
        )
        return not is_given_up

    def forget(self, ref: VenueOrderRef) -> None:
        self._cancels.pop(ref, None)

    def due(
        self, venue: Venue, limit: int, *, skipping: Container[VenueOrderRef] = ()
    ) -> list[OpenOrderRef]:
        """Up to `limit` cancels to repeat now, those that have waited longest first.

        Each Account has one before any has a second, so that one with many holds up no other.
        """
        now = time.monotonic()
        waiting = [
            (ref, cancel)
            for ref, cancel in self._cancels.items()
            if cancel.venue is venue
            and cancel.due_at <= now
            and not cancel.is_under_way
            and ref not in skipping
        ]
        earlier: Counter[UUID] = Counter()
        ranked: list[tuple[int, OpenOrderRef]] = []
        for ref, cancel in sorted(waiting, key=lambda each: each[1].due_at):
            ranked.append((earlier[ref.account_id], OpenOrderRef(ref, cancel.symbol)))
            earlier[ref.account_id] += 1
        return [order for _, order in sorted(ranked, key=lambda each: each[0])[:limit]]
