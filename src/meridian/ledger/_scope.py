from uuid import UUID

from meridian.bus import Connection


def set_account_scope(connection: Connection, account_id: UUID) -> None:
    """Let the current transaction see only this Account's rows (ADR 0010)."""
    connection.execute("SELECT set_config('meridian.account_id', %s, true)", (str(account_id),))
