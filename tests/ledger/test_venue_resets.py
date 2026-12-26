"""A Venue reset closes the old balances, opens the new grant and starts a period (ADR 0007)."""

from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from postgres_cluster import PostgresCluster
from sqlalchemy import create_engine

from meridian.bus import BusEvent, encode_event
from meridian.ledger.cli import main as ledger_cli

from .service import LedgerDatabaseUrls, LedgerService, fill, grant, periods, reset


def test_reset_closes_the_old_balances_and_opens_the_new_grant(
    ledger: LedgerService, account_id: UUID
) -> None:
    wipe = reset(account_id, USDT="12000", ETH="3")
    ledger.book(
        [
            grant(account_id, USDT="10000", BNB="1"),
            fill(account_id, "BUY", "0.1", "60000", fee="0.25", fee_asset="BNB"),
            wipe,
            wipe,
        ]
    )

    held = {asset: amount for asset, amount in ledger.holdings(account_id).items() if amount}
    assert held == {"USDT": Decimal(12000), "ETH": Decimal(3)}
    postings = ledger.query(
        """
        SELECT a.kind, a.asset, p.amount FROM postings p
        JOIN ledger_accounts a ON a.id = p.ledger_account_id
        JOIN journal_entries e ON e.id = p.entry_id
        WHERE e.source_event_id = %s AND e.kind = 'venue_reset' AND e.venue = 'binance_testnet'
        ORDER BY p.id
        """,
        wipe.event_id,
    )
    assert postings == [
        ("holding", "BNB", Decimal("-0.75")),
        ("funding", "BNB", Decimal("0.75")),
        ("holding", "BTC", Decimal("-0.1")),
        ("funding", "BTC", Decimal("0.1")),
        ("holding", "USDT", Decimal(-4000)),
        ("funding", "USDT", Decimal(4000)),
        ("trading_clearing", "BTC", Decimal("0.1")),
        ("funding", "BTC", Decimal("-0.1")),
        ("trading_clearing", "USDT", Decimal(-6000)),
        ("funding", "USDT", Decimal(6000)),
        ("holding", "USDT", Decimal(12000)),
        ("funding", "USDT", Decimal(-12000)),
        ("holding", "ETH", Decimal(3)),
        ("funding", "ETH", Decimal(-3)),
    ]


def test_position_starts_over_and_realized_pnl_and_fees_stay(
    ledger: LedgerService, account_id: UUID
) -> None:
    ledger.book(
        [
            grant(account_id, USDT="100000"),
            fill(account_id, "BUY", "2", "10000", fee="5"),
            fill(account_id, "SELL", "1", "11000"),
            reset(account_id, USDT="100000"),
        ]
    )
    [emptied] = ledger.positions(account_id).values()
    assert (emptied.quantity, emptied.average_cost) == (Decimal(0), None)

    ledger.book(
        [fill(account_id, "BUY", "1", "500"), fill(account_id, "SELL", "0.5", "700", fee="1")]
    )

    [position] = ledger.positions(account_id).values()
    assert (position.quantity, position.average_cost) == (Decimal("0.5"), Decimal(500))
    quote = ledger.balances(account_id)["USDT"]
    assert quote.holding == 99849
    assert quote.fees == 6
    assert quote.realized_pnl == 1100


def test_balances_of_any_length_are_closed_exactly(ledger: LedgerService, account_id: UUID) -> None:
    longest = "9999999999.99999999"
    ledger.book(
        [
            grant(account_id, USDT="1"),
            fill(account_id, "SELL", longest, longest),
            reset(account_id, USDT="1"),
        ]
    )

    assert ledger.holdings(account_id) == {"BTC": 0, "USDT": 1}


def test_each_reset_ends_the_reconciliation_period_and_starts_the_next(
    ledger: LedgerService, account_id: UUID
) -> None:
    opening = grant(account_id, USDT="10000")
    first, second = reset(account_id, USDT="10000"), reset(account_id, USDT="10000")
    old, new = fill(account_id, "BUY", "1", "100"), fill(account_id, "BUY", "1", "100")

    ledger.book([opening, old, first, second, new, first])

    assert periods(ledger, account_id) == [
        (opening.granted_at, first.granted_at, [old.venue_fill_id]),
        (first.granted_at, second.granted_at, []),
        (second.granted_at, None, [new.venue_fill_id]),
    ]


def test_empty_grant_and_reset_start_periods_too(ledger: LedgerService, account_id: UUID) -> None:
    opening = grant(account_id)
    wipe = reset(account_id)
    ledger.book([opening, wipe])

    assert periods(ledger, account_id) == [
        (opening.granted_at, wipe.granted_at, []),
        (wipe.granted_at, None, []),
    ]


def test_other_accounts_are_untouched_by_a_reset(ledger: LedgerService, account_id: UUID) -> None:
    other = uuid4()
    opening = grant(other, USDT="1000")

    ledger.book(
        [
            opening,
            grant(account_id, USDT="10000"),
            fill(other, "BUY", "1", "100"),
            reset(account_id, USDT="10000"),
        ]
    )

    assert ledger.holdings(other) == {"BTC": 1, "USDT": 900}
    assert ledger.positions(other)["BTCUSDT"].quantity == 1
    [(started_at, ended_at, _)] = periods(ledger, other)
    assert (started_at, ended_at) == (opening.granted_at, None)


def test_upgrade_books_the_events_that_were_held_back(
    postgres: PostgresCluster, bus: str, account_id: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until revision 0003 the Ledger kept a reset, and all that followed it, in held_events."""
    postgres.create_database("ledger_with_held_events")
    urls = LedgerDatabaseUrls(
        owner=postgres.url("postgres", "ledger_with_held_events"),
        app=postgres.url("ledger_app", "ledger_with_held_events"),
    )
    upgrade_to(urls.owner, "0002")
    opened_at = book_grant_as_of_0002(urls.owner, account_id, "10000")
    other = uuid4()
    first, second = reset(account_id, USDT="500"), reset(account_id, USDT="700")
    after = fill(account_id, "BUY", "1", "100")
    hold(urls.owner, [first, reset(other, BTC="1"), second, after])
    monkeypatch.setenv("MERIDIAN_LEDGER_OWNER_DATABASE_URL", urls.owner)

    assert ledger_cli(["migrate"]) == 0

    upgraded = LedgerService(urls, bus)
    assert upgraded.holdings(account_id) == {"BTC": 1, "USDT": 600}
    assert upgraded.holdings(other) == {"BTC": 1}
    assert periods(upgraded, account_id) == [
        (opened_at, first.granted_at, []),
        (first.granted_at, second.granted_at, []),
        (second.granted_at, None, [after.venue_fill_id]),
    ]
    assert upgraded.query("SELECT to_regclass('held_events')") == [(None,)]


def upgrade_to(database_url: str, revision: str) -> None:
    config = Config()
    config.set_main_option("script_location", "meridian.ledger:migrations")
    engine = create_engine("postgresql+psycopg://", creator=lambda: psycopg.connect(database_url))
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, revision)
    engine.dispose()


def book_grant_as_of_0002(database_url: str, account_id: UUID, usdt: str) -> datetime:
    with psycopg.connect(database_url) as connection:
        row = connection.execute(
            """
            WITH entry AS (
                INSERT INTO journal_entries
                    (owner_account_id, source_event_id, kind, venue, created_by, occurred_at)
                VALUES (%(account)s, gen_random_uuid(), 'venue_grant', 'binance_testnet', 'ledger',
                        now())
                RETURNING id, occurred_at
            ), accounts AS (
                INSERT INTO ledger_accounts (owner_account_id, kind, asset)
                VALUES (%(account)s, 'holding', 'USDT'), (%(account)s, 'funding', 'USDT')
                RETURNING id, kind
            ), posted AS (
                INSERT INTO postings (entry_id, ledger_account_id, owner_account_id, asset, amount)
                SELECT entry.id, accounts.id, %(account)s, 'USDT',
                       CASE kind WHEN 'holding' THEN %(usdt)s::numeric ELSE -%(usdt)s::numeric END
                FROM entry, accounts
            )
            SELECT occurred_at FROM entry
            """,
            {"account": account_id, "usdt": usdt},
        ).fetchone()
        assert row is not None
        opened_at: datetime = row[0]
        return opened_at


def hold(database_url: str, events: list[BusEvent]) -> None:
    with psycopg.connect(database_url) as connection:
        for event in events:
            connection.execute(
                "INSERT INTO held_events (event_id, owner_account_id, payload) VALUES (%s, %s, %s)",
                (event.event_id, event.account_id, encode_event(event)),
            )
