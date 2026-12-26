"""Reading one Account's books."""

from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from meridian.bus import Connection
from meridian.ledger._scope import set_account_scope


@dataclass(frozen=True, slots=True)
class AssetBalance:
    """An Account's totals in one Asset."""

    asset: str
    holding: Decimal
    fees: Decimal
    """Fees paid so far, already taken out of the holding."""
    realized_pnl: Decimal
    """Against Average cost and before fees; a loss is negative."""


@dataclass(frozen=True, slots=True)
class Position:
    """What an Account's fills in one symbol add up to, before fees.

    It differs from the holding of the coin, which fees and funding also move.
    """

    symbol: str
    quantity: Decimal
    """Negative when more was sold than bought."""
    average_cost: Decimal | None
    """None when nothing is held."""


def read_balances(connection: Connection, account_id: UUID) -> list[AssetBalance]:
    """Every Asset the Account has ever held, by name."""
    with connection.transaction():
        set_account_scope(connection, account_id)
        rows = connection.execute(
            """
            SELECT a.asset,
                   coalesce(sum(p.amount) FILTER (WHERE a.kind = 'holding'), 0) AS holding,
                   coalesce(sum(p.amount) FILTER (WHERE a.kind = 'fee'), 0) AS fees,
                   coalesce(-sum(p.amount) FILTER (WHERE a.kind = 'realized_pnl'), 0)
                       AS realized_pnl
            FROM ledger_accounts a JOIN postings p ON p.ledger_account_id = a.id
            WHERE a.owner_account_id = %s GROUP BY a.asset ORDER BY a.asset
            """,
            (account_id,),
        ).fetchall()
    return [AssetBalance(**row) for row in rows]


def read_positions(connection: Connection, account_id: UUID) -> list[Position]:
    """Every symbol the Account has traded, by name."""
    with connection.transaction():
        set_account_scope(connection, account_id)
        rows = connection.execute(
            """
            SELECT symbol, quantity, cost / nullif(quantity, 0) AS average_cost
            FROM positions WHERE owner_account_id = %s ORDER BY symbol
            """,
            (account_id,),
        ).fetchall()
    return [Position(**row) for row in rows]
