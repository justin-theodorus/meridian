"""What the database itself refuses, whoever writes to it: LG-1, LG-6 and LG-8."""

import os
import subprocess
from collections.abc import Iterator
from contextlib import closing
from uuid import UUID, uuid4

import psycopg
import pytest
from processes import TIMEOUT_SECONDS

from meridian.bus import BusEvent
from meridian.ledger import CONSUMER_NAME

from .service import LEDGER_COMMAND, LedgerDatabaseUrls, LedgerService, fill, grant, reset

ACCOUNT_SCOPED_TABLES = (
    "ledger_accounts",
    "journal_entries",
    "postings",
    "positions",
    "reconciliation_periods",
)


@pytest.fixture
def app(ledger_database: LedgerDatabaseUrls, account_id: UUID) -> Iterator[psycopg.Connection]:
    """One transaction as the Ledger's own role, scoped to the Account."""
    with closing(psycopg.connect(ledger_database.app)) as connection:
        scope_to(connection, account_id)
        yield connection


def scope_to(connection: psycopg.Connection, account_id: UUID) -> None:
    connection.execute("SELECT set_config('meridian.account_id', %s, true)", (str(account_id),))


def add_entry(connection: psycopg.Connection, account_id: UUID) -> int:
    row = connection.execute(
        """
        INSERT INTO journal_entries
            (owner_account_id, source_event_id, kind, created_by, occurred_at)
        VALUES (%s, %s, 'cash_movement', 'test', now()) RETURNING id
        """,
        (account_id, uuid4()),
    ).fetchone()
    assert row is not None
    return int(row[0])


def post(
    connection: psycopg.Connection,
    entry_id: int,
    account_id: UUID,
    kind: str,
    asset: str,
    amount: str,
) -> None:
    connection.execute(
        """
        WITH ledger_account AS (
            INSERT INTO ledger_accounts (owner_account_id, kind, asset) VALUES (%s, %s, %s)
            RETURNING id, owner_account_id, asset)
        INSERT INTO postings (entry_id, ledger_account_id, owner_account_id, asset, amount)
        SELECT %s, id, owner_account_id, asset, %s FROM ledger_account
        """,
        (account_id, kind, asset, entry_id, amount),
    )


def test_balanced_entry_is_accepted(app: psycopg.Connection, account_id: UUID) -> None:
    entry_id = add_entry(app, account_id)
    post(app, entry_id, account_id, "holding", "SGD", "10")
    post(app, entry_id, account_id, "funding", "SGD", "-10")

    app.commit()


@pytest.mark.parametrize(
    "postings",
    [
        [],
        [("holding", "SGD", "10")],
        [("holding", "SGD", "10"), ("funding", "SGD", "-9.99999999")],
        [("holding", "SGD", "10"), ("funding", "USD", "-10")],
        [("holding", "SGD", "NaN"), ("funding", "SGD", "NaN")],
    ],
    ids=["empty", "one-leg", "off-by-a-little", "sums-to-zero-only-across-assets", "nan"],
)
def test_entry_that_does_not_sum_to_zero_per_asset_cannot_be_committed(
    postings: list[tuple[str, str, str]], app: psycopg.Connection, account_id: UUID
) -> None:
    entry_id = add_entry(app, account_id)
    for each in postings:
        post(app, entry_id, account_id, *each)

    with pytest.raises(psycopg.errors.CheckViolation):
        app.commit()


def test_unbalanced_entry_is_caught_after_the_scope_moved_on(
    app: psycopg.Connection, account_id: UUID
) -> None:
    post(app, add_entry(app, account_id), account_id, "holding", "SGD", "10")
    scope_to(app, uuid4())

    with pytest.raises(psycopg.errors.CheckViolation):
        app.commit()


def test_committed_entry_takes_no_more_postings(app: psycopg.Connection, account_id: UUID) -> None:
    entry_id = add_entry(app, account_id)
    post(app, entry_id, account_id, "holding", "SGD", "10")
    post(app, entry_id, account_id, "funding", "SGD", "-10")
    app.commit()

    scope_to(app, account_id)
    post(app, entry_id, account_id, "holding", "USD", "5")
    post(app, entry_id, account_id, "funding", "USD", "-5")
    with pytest.raises(psycopg.errors.CheckViolation):
        app.commit()


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE journal_entries SET created_by = 'someone else'",
        "DELETE FROM journal_entries",
        "UPDATE postings SET amount = amount * 2",
        "DELETE FROM postings",
        "TRUNCATE journal_entries, postings CASCADE",
    ],
)
def test_history_cannot_be_changed_even_by_the_owner(
    statement: str, ledger: LedgerService, account_id: UUID
) -> None:
    ledger.book([fill(account_id, "BUY", "1", "100")])

    for url, error in [
        (ledger.database.app, psycopg.errors.InsufficientPrivilege),
        (ledger.database.owner, psycopg.errors.RaiseException),
    ]:
        with closing(psycopg.connect(url)) as connection, pytest.raises(error):
            connection.execute(statement.encode())


def test_entry_names_its_source_event_and_venue_fill(
    ledger: LedgerService, account_id: UUID
) -> None:
    event = fill(account_id, "BUY", "1", "100", fee="0.1")
    ledger.book([event])

    assert ledger.query(
        """
        SELECT kind, source_event_id, venue, venue_fill_id, created_by, occurred_at
        FROM journal_entries WHERE owner_account_id = %s
        """,
        account_id,
    ) == [
        (
            *("fill", event.event_id, "simulator", event.venue_fill_id),
            *(CONSUMER_NAME, event.filled_at),
        )
    ]


def test_every_entry_from_the_bus_names_the_ledger_and_its_event(
    ledger: LedgerService, account_id: UUID
) -> None:
    events: list[BusEvent] = [
        grant(account_id, USDT="1000"),
        fill(account_id, "BUY", "1", "100"),
        reset(account_id, USDT="500"),
    ]
    ledger.book(events)

    assert ledger.query(
        """
        SELECT kind, created_by, source_event_id FROM journal_entries
        WHERE owner_account_id = %s ORDER BY id
        """,
        account_id,
    ) == [
        (kind, CONSUMER_NAME, event.event_id)
        for kind, event in zip(("venue_grant", "fill", "venue_reset"), events, strict=True)
    ]


@pytest.mark.parametrize(
    ("source_event_id", "created_by", "error"),
    [
        (None, "ledger", psycopg.errors.NotNullViolation),
        (uuid4(), None, psycopg.errors.NotNullViolation),
        (uuid4(), "", psycopg.errors.CheckViolation),
        (uuid4(), "  ", psycopg.errors.CheckViolation),
    ],
    ids=["no-event", "no-creator", "empty-creator", "blank-creator"],
)
def test_entry_without_a_creator_or_source_event_is_refused(
    source_event_id: UUID | None,
    created_by: str | None,
    error: type[Exception],
    app: psycopg.Connection,
    account_id: UUID,
) -> None:
    with pytest.raises(error):
        app.execute(
            """
            INSERT INTO journal_entries
                (owner_account_id, source_event_id, kind, created_by, occurred_at)
            VALUES (%s, %s, 'cash_movement', %s, now())
            """,
            (account_id, source_event_id, created_by),
        )


def test_one_accounts_rows_are_invisible_and_closed_to_another(
    ledger: LedgerService, app: psycopg.Connection, account_id: UUID
) -> None:
    other = uuid4()
    for each in (account_id, other):
        ledger.book([grant(each, USDT="100"), fill(each, "BUY", "1", "100")])

    for table in ACCOUNT_SCOPED_TABLES:
        rows = app.execute(f"SELECT DISTINCT owner_account_id FROM {table}".encode()).fetchall()
        assert rows == [(account_id,)], table
    assert ledger.positions(other).keys() == {"BTCUSDT"}
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        add_entry(app, other)


def test_transaction_without_a_scope_sees_nothing(ledger: LedgerService, account_id: UUID) -> None:
    ledger.book([grant(account_id, USDT="100"), fill(account_id, "BUY", "1", "100")])

    with closing(psycopg.connect(ledger.database.app)) as connection:
        for table in ACCOUNT_SCOPED_TABLES:
            assert connection.execute(f"SELECT * FROM {table}".encode()).fetchall() == []


def test_every_account_scoped_table_has_row_level_security(
    ledger_database: LedgerDatabaseUrls,
) -> None:
    with closing(psycopg.connect(ledger_database.owner)) as connection:
        unprotected = connection.execute(
            """
            SELECT relname FROM pg_class
            WHERE relkind IN ('r', 'p') AND relnamespace = 'public'::regnamespace
              AND NOT relrowsecurity ORDER BY relname
            """
        ).fetchall()

    # Neither holds anything of an Account's.
    assert unprotected == [("alembic_version",), ("processed_events",)]


def test_ledger_refuses_a_role_that_escapes_row_level_security(
    ledger_database: LedgerDatabaseUrls, bus: str
) -> None:
    result = subprocess.run(
        [LEDGER_COMMAND, "consume"],
        env={
            **os.environ,
            "MERIDIAN_LEDGER_DATABASE_URL": ledger_database.owner,
            "MERIDIAN_KAFKA_BOOTSTRAP_SERVERS": bus,
        },
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
    )

    assert result.returncode != 0
    assert "row-level security" in result.stderr
