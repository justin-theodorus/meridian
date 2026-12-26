"""Holds back what the Ledger cannot book yet: a Venue reset, until #40 adds its Journal entry.

The rest of that Account's events are held back behind it, because booking them on the balances
from before the reset would be wrong. So its books stand still as they were at the reset, while
every other Account's go on. Book the held events in order of `position`.
"""

import logging

from meridian.bus import BusEvent, Connection, VenueResetEvent, encode_event
from meridian.ledger._posting import book_event
from meridian.ledger._scope import set_account_scope

logger = logging.getLogger(__name__)


def book_or_hold(connection: Connection, event: BusEvent) -> None:
    set_account_scope(connection, event.account_id)
    if not isinstance(event, VenueResetEvent) and not _has_held_events(connection, event):
        book_event(connection, event)
        return
    connection.execute(
        "INSERT INTO held_events (event_id, owner_account_id, payload) VALUES (%s, %s, %s)",
        (event.event_id, event.account_id, encode_event(event)),
    )
    logger.error(
        "Account %s: held back the %s event %s; its books stand still since its Venue reset",
        event.account_id,
        event.event_type,
        event.event_id,
    )


def _has_held_events(connection: Connection, event: BusEvent) -> bool:
    held = connection.execute(
        "SELECT 1 FROM held_events WHERE owner_account_id = %s LIMIT 1", (event.account_id,)
    )
    return held.fetchone() is not None
