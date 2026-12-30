"""How far the gateway got through a Venue's updates, kept across restarts."""

from meridian.gateway.database import GatewayDatabase
from meridian.gateway.simulator_venue import TapePosition
from meridian.gateway.venue import Venue


class SavedCursor:
    """Implements `CursorStore` for one Venue."""

    def __init__(self, database: GatewayDatabase, venue: Venue) -> None:
        self._database = database
        self._venue = venue

    async def load(self) -> TapePosition | None:
        async with self._database.transaction() as connection:
            cursor = await connection.execute(
                "SELECT position, tape_id FROM venue_cursors WHERE venue = %s", (self._venue.value,)
            )
            row = await cursor.fetchone()
        return None if row is None else TapePosition(row["position"], row["tape_id"])

    async def save(self, position: TapePosition) -> None:
        async with self._database.transaction() as connection:
            await connection.execute(
                """
                INSERT INTO venue_cursors (venue, position, tape_id) VALUES (%s, %s, %s)
                ON CONFLICT (venue) DO UPDATE SET position = excluded.position,
                    tape_id = excluded.tape_id, saved_at = excluded.saved_at
                """,
                (self._venue.value, position.cursor, position.tape_id),
            )
