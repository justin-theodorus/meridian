"""Tells an Account's streams, within this process, that it has new events to read."""

import asyncio
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID


class AccountChanges:
    """Enough without Postgres's NOTIFY, because only one gateway runs per database."""

    def __init__(self) -> None:
        self._watchers: defaultdict[UUID, set[asyncio.Event]] = defaultdict(set)

    @contextmanager
    def watch(self, account_id: UUID) -> Iterator[asyncio.Event]:
        """An event that is set at every change until the context ends. The watcher clears it."""
        changed = asyncio.Event()
        self._watchers[account_id].add(changed)
        try:
            yield changed
        finally:
            self._watchers[account_id].discard(changed)
            if not self._watchers[account_id]:
                del self._watchers[account_id]

    def watcher_count(self, account_id: UUID) -> int:
        return len(self._watchers.get(account_id, ()))

    def announce(self, account_id: UUID) -> None:
        for changed in self._watchers.get(account_id, ()):
            changed.set()
