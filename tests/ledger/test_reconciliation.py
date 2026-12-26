"""Comparing the books with a Venue's records. How a report reaches a User is tested through the
gateway, in tests/gateway/test_reconciliations.py."""

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest

from meridian.bus import FillEvent, VenueGrantEvent

from .service import LedgerDatabaseUrls, LedgerService, fill, grant, reset


def as_listed(event: FillEvent, **changes: Any) -> dict[str, Any]:
    """The fill as the Venue lists it."""
    wire = event.model_dump(
        mode="json",
        include={"venue_fill_id", "symbol", "side", "price", "quantity", "fee", "fee_asset"},
    )
    return {**wire, "filled_at": event.filled_at.isoformat(), **changes}


def reconcile(
    ledger_api: str,
    since: VenueGrantEvent | Any,
    balances: dict[str, str],
    fills: list[dict[str, Any]],
    *,
    positions: dict[str, str] | None = None,
    started_at: datetime | None = None,
    keeps_differences: bool = True,
) -> httpx.Response:
    return httpx.post(
        f"{ledger_api}/accounts/{since.account_id}/reconciliations",
        json={
            "source": "venue_api",
            "period_started_at": (started_at or since.granted_at).isoformat(),
            "venue": {"balances": balances, "fills": fills},
            "gateway_positions": positions or {},
            "keeps_differences": keeps_differences,
        },
    )


def test_amounts_of_any_length_are_compared_exactly(
    ledger: LedgerService, ledger_api: str, account_id: UUID
) -> None:
    longest = "9999999999.99999999"
    opening = grant(account_id, USDT="1")
    trade = fill(account_id, "SELL", longest, longest)
    ledger.book([opening, trade])
    balances = {"BTC": f"-{longest}", "USDT": "99999999999999999801.0000000000000001"}
    positions = {"BTCUSDT": f"-{longest}"}

    exact = reconcile(ledger_api, opening, balances, [as_listed(trade)], positions=positions)
    assert exact.json()["is_clean"] is True, exact.text

    balances["USDT"] = "99999999999999999801.0000000000000002"
    off = reconcile(ledger_api, opening, balances, [as_listed(trade)], positions=positions)
    assert off.json()["differences"]["balances"] == [
        {
            "asset": "USDT",
            "venue": "99999999999999999801.0000000000000002",
            "ledger": "99999999999999999801.0000000000000001",
        }
    ]


def test_fee_in_the_traded_coin_is_part_of_what_the_fill_moved(
    ledger: LedgerService, ledger_api: str, account_id: UUID
) -> None:
    opening = grant(account_id, USDT="100")
    trade = fill(account_id, "BUY", "1", "10", fee="0.1", fee_asset="BTC")
    ledger.book([opening, trade])
    balances, positions = {"BTC": "0.9", "USDT": "90"}, {"BTCUSDT": "1"}

    same = reconcile(ledger_api, opening, balances, [as_listed(trade)], positions=positions)
    assert same.json()["is_clean"] is True, same.text

    other_fee = [as_listed(trade, fee="0.2")]
    report = reconcile(ledger_api, opening, balances, other_fee, positions=positions).json()
    [difference] = report["differences"]["fills"]
    assert difference["venue"] == {"BTC": "0.8", "USDT": "-10"}
    assert difference["ledger"] == {"BTC": "0.9", "USDT": "-10"}


def test_fill_booked_before_the_reset_is_told_by_its_booking_and_not_by_its_time(
    ledger: LedgerService, ledger_api: str, account_id: UUID
) -> None:
    before = fill(account_id, "BUY", "1", "10")
    wipe = reset(account_id, USDT="100")
    ledger.book([grant(account_id, USDT="100"), before, wipe])
    # The Venue's clock is ahead.
    late = (wipe.granted_at + timedelta(seconds=1)).isoformat()

    listed = [as_listed(before, filled_at=late)]
    report = reconcile(ledger_api, wipe, {"USDT": "100"}, listed).json()
    assert (report["is_clean"], report["earlier_fills"]) == (True, 1)

    # An ID that returned after the reset names another fill.
    reused = [as_listed(before, filled_at=late, quantity="2")]
    report = reconcile(ledger_api, wipe, {"USDT": "100"}, reused).json()
    [difference] = report["differences"]["fills"]
    assert (difference["venue"], difference["ledger"]) == ({"BTC": "2", "USDT": "-20"}, None)


def test_fill_of_an_earlier_period_that_the_venue_forgot_is_no_difference(
    ledger: LedgerService, ledger_api: str, account_id: UUID
) -> None:
    wipe = reset(account_id, USDT="100")
    ledger.book([grant(account_id, USDT="100"), fill(account_id, "BUY", "1", "10"), wipe])

    assert reconcile(ledger_api, wipe, {"USDT": "100"}, []).json()["is_clean"] is True


def test_period_the_ledger_has_not_booked_is_refused(
    ledger: LedgerService, ledger_api: str, account_id: UUID
) -> None:
    opening = grant(account_id, USDT="100")
    assert reconcile(ledger_api, opening, {"USDT": "100"}, []).status_code == 409

    ledger.book([opening])
    later = opening.granted_at + timedelta(microseconds=1)
    response = reconcile(ledger_api, opening, {"USDT": "100"}, [], started_at=later)
    assert response.status_code == 409


def test_differences_are_saved_only_when_asked(
    ledger: LedgerService, ledger_api: str, account_id: UUID
) -> None:
    opening = grant(account_id, USDT="100")
    ledger.book([opening])

    assert reconcile(ledger_api, opening, {}, [], keeps_differences=False).json() is None
    clean = reconcile(ledger_api, opening, {"USDT": "100"}, [], keeps_differences=False).json()
    saved = ledger.query(
        "SELECT id::text FROM reconciliations WHERE owner_account_id = %s", account_id
    )
    assert saved == [(clean["id"],)]


def test_reports_are_hidden_from_other_accounts_and_cannot_change(
    ledger: LedgerService,
    ledger_api: str,
    ledger_database: LedgerDatabaseUrls,
    account_id: UUID,
) -> None:
    opening = grant(account_id, USDT="100")
    ledger.book([opening])
    report_id = reconcile(ledger_api, opening, {"USDT": "100"}, []).json()["id"]

    assert (
        httpx.get(f"{ledger_api}/accounts/{uuid4()}/reconciliations/{report_id}").status_code == 404
    )
    with psycopg.connect(ledger_database.app) as connection:
        assert connection.execute("SELECT * FROM reconciliations").fetchall() == []
        connection.execute("SELECT set_config('meridian.account_id', %s, true)", (str(account_id),))
        assert len(connection.execute("SELECT * FROM reconciliations").fetchall()) == 1
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("UPDATE reconciliations SET matched_fills = 9")
