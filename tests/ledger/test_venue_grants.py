"""The fills topic also carries Venue grants, which open an Account's books (ADR 0007)."""

from decimal import Decimal
from uuid import UUID

from .service import LedgerService, fill, grant


def test_venue_grant_opens_the_books_against_the_funding_account(
    ledger: LedgerService, account_id: UUID
) -> None:
    opening = grant(account_id, BTC="1", USDT="10000")

    ledger.book([opening, opening, fill(account_id, "BUY", "0.1", "60000")])

    assert ledger.holdings(account_id) == {"BTC": Decimal("1.1"), "USDT": Decimal(4000)}
    funding = ledger.query(
        """
        SELECT e.kind, e.venue, a.asset, p.amount FROM postings p
        JOIN ledger_accounts a ON a.id = p.ledger_account_id
        JOIN journal_entries e ON e.id = p.entry_id
        WHERE a.kind = 'funding' AND a.owner_account_id = %s ORDER BY a.asset
        """,
        account_id,
    )
    assert funding == [
        ("venue_grant", "binance_testnet", "BTC", Decimal(-1)),
        ("venue_grant", "binance_testnet", "USDT", Decimal(-10000)),
    ]


def test_granted_coins_are_not_a_position(ledger: LedgerService, account_id: UUID) -> None:
    ledger.book([grant(account_id, BTC="1")])

    assert ledger.positions(account_id) == {}


def test_empty_venue_grant_books_nothing(ledger: LedgerService, account_id: UUID) -> None:
    ledger.book([grant(account_id), fill(account_id, "BUY", "1", "100")])

    assert ledger.entry_count(account_id) == 1
