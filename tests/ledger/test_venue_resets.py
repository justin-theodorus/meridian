"""Until the Ledger can book a Venue reset (#40), it holds the reset back without losing it."""

from decimal import Decimal
from uuid import UUID, uuid4

from meridian.bus import BusEvent, decode_event

from .service import LedgerService, fill, grant, reset


def held(ledger: LedgerService, account_id: UUID) -> list[BusEvent]:
    rows = ledger.query(
        "SELECT payload FROM held_events WHERE owner_account_id = %s ORDER BY position", account_id
    )
    return [decode_event(payload.encode()) for (payload,) in rows]


def test_reset_and_all_that_follows_it_are_held_back_once_and_in_order(
    ledger: LedgerService, account_id: UUID
) -> None:
    before: list[BusEvent] = [
        grant(account_id, USDT="10000"),
        fill(account_id, "BUY", "0.1", "60000"),
    ]
    since: list[BusEvent] = [
        reset(account_id, USDT="10000"),
        fill(account_id, "BUY", "0.5", "50000", fee="0.00012", fee_asset="BNB"),
        reset(account_id, USDT="12000", BTC="1"),
    ]

    ledger.book([*before, *since, *since])

    assert held(ledger, account_id) == since
    assert ledger.holdings(account_id) == {"BTC": Decimal("0.1"), "USDT": Decimal(4000)}


def test_other_accounts_are_booked_after_a_reset(ledger: LedgerService, account_id: UUID) -> None:
    other = uuid4()

    ledger.book([reset(account_id, USDT="10000"), fill(other, "BUY", "1", "100")])

    assert ledger.holdings(other) == {"BTC": Decimal(1), "USDT": Decimal(-100)}
    assert held(ledger, other) == []
