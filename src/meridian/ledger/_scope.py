from typing import Any
from uuid import UUID

import psycopg

from meridian.bus import Connection
from meridian.postgres import ROLE_ESCAPES_ISOLATION


def set_account_scope(connection: Connection, account_id: UUID) -> None:
    """Let the current transaction see only this Account's rows (ADR 0010)."""
    connection.execute("SELECT set_config('meridian.account_id', %s, true)", (str(account_id),))


def refuse_role_that_escapes_isolation(connection: psycopg.Connection[Any]) -> None:
    if connection.execute(ROLE_ESCAPES_ISOLATION).fetchone() is not None:
        raise RuntimeError("the Ledger's database role bypasses row-level security; use ledger_app")
