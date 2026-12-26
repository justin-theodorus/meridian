"""Booking Cash movements and FX conversions. What a User gets to see of them is tested through the
gateway, in tests/gateway/test_funding.py."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import Any, get_args
from uuid import UUID, uuid4

import httpx
import pytest

from meridian.ledger import FundingAsset
from meridian.ledger._posting import ASSETS

from .service import LedgerService, fill


def record(ledger_api: str, account_id: UUID, what: str, **body: Any) -> httpx.Response:
    return httpx.post(
        f"{ledger_api}/accounts/{account_id}/{what}",
        json={"event_id": str(uuid4()), "created_by": "test"} | body,
    )


def move(ledger_api: str, account_id: UUID, kind: str, amount: str, asset: str) -> httpx.Response:
    return record(ledger_api, account_id, "cash-movements", kind=kind, amount=amount, asset=asset)


def convert(
    ledger_api: str, account_id: UUID, amount: str, sold: str, rate: str, bought: str
) -> httpx.Response:
    return record(
        ledger_api,
        account_id,
        "fx-conversions",
        from_asset=sold,
        from_amount=amount,
        to_asset=bought,
        rate=rate,
    )


def entries(ledger: LedgerService, account_id: UUID) -> list[tuple[str, dict[str, Decimal]]]:
    """Each Journal entry's kind and Postings, by Ledger account."""
    rows = ledger.query(
        """
        SELECT e.id, e.kind, a.kind || ' ' || a.asset, p.amount
        FROM journal_entries e JOIN postings p ON p.entry_id = e.id
        JOIN ledger_accounts a ON a.id = p.ledger_account_id
        WHERE e.owner_account_id = %s ORDER BY e.id
        """,
        account_id,
    )
    found: dict[int, tuple[str, dict[str, Decimal]]] = {}
    for entry_id, kind, ledger_account, amount in rows:
        found.setdefault(entry_id, (kind, {}))[1][ledger_account] = amount
    return list(found.values())


def test_cash_movements_are_booked_against_the_funding_account(
    ledger: LedgerService, ledger_api: str, account_id: UUID
) -> None:
    assert move(ledger_api, account_id, "deposit", "100", "SGD").status_code == 200
    assert move(ledger_api, account_id, "withdrawal", "100", "SGD").status_code == 200

    assert entries(ledger, account_id) == [
        ("cash_movement", {"holding SGD": Decimal(100), "funding SGD": Decimal(-100)}),
        ("cash_movement", {"holding SGD": Decimal(-100), "funding SGD": Decimal(100)}),
    ]


def test_fx_conversion_passes_both_assets_through_fx_clearing(
    ledger: LedgerService, ledger_api: str, account_id: UUID
) -> None:
    move(ledger_api, account_id, "deposit", "100", "SGD")
    assert convert(ledger_api, account_id, "40", "SGD", "0.75", "USD").status_code == 200

    assert entries(ledger, account_id)[1:] == [
        (
            "fx_conversion",
            {
                "holding SGD": Decimal(-40),
                "fx_clearing SGD": Decimal(40),
                "fx_clearing USD": Decimal(-30),
                "holding USD": Decimal(30),
            },
        )
    ]


def test_converted_amount_is_never_rounded(
    ledger: LedgerService, ledger_api: str, account_id: UUID
) -> None:
    amount, rate = "9999999999.99999999", "9999999999.999999999999999999"
    move(ledger_api, account_id, "deposit", amount, "IDR")

    converted = convert(ledger_api, account_id, amount, "IDR", rate, "SGD")

    exact = "99999999999999999899.99999999000000000000000001"
    assert converted.json()["to_amount"] == exact
    assert ledger.holdings(account_id) == {"IDR": Decimal(0), "SGD": Decimal(exact)}


def test_concurrent_withdrawals_cannot_take_out_more_than_there_is(
    ledger: LedgerService, ledger_api: str, account_id: UUID
) -> None:
    move(ledger_api, account_id, "deposit", "3", "USDT")

    with ThreadPoolExecutor(10) as callers:
        answers = callers.map(
            lambda _: move(ledger_api, account_id, "withdrawal", "1", "USDT").status_code, range(10)
        )
        assert sorted(answers) == [200] * 3 + [409] * 7

    assert ledger.holdings(account_id) == {"USDT": Decimal(0)}


def test_concurrent_repeats_are_booked_once(
    ledger: LedgerService, ledger_api: str, account_id: UUID
) -> None:
    body = {"event_id": str(uuid4()), "kind": "deposit", "amount": "1", "asset": "USD"}

    with ThreadPoolExecutor(10) as callers:
        answers = list(
            callers.map(
                lambda _: record(ledger_api, account_id, "cash-movements", **body), range(10)
            )
        )

    assert {each.status_code for each in answers} == {200}
    assert len({each.text for each in answers}) == 1
    assert ledger.entry_count(account_id) == 1


def test_what_a_fill_left_can_be_withdrawn(
    ledger: LedgerService, ledger_api: str, account_id: UUID
) -> None:
    move(ledger_api, account_id, "deposit", "100", "USDT")
    ledger.book([fill(account_id, "BUY", "1", "60", fee="1")])

    assert move(ledger_api, account_id, "withdrawal", "40", "USDT").status_code == 409
    assert move(ledger_api, account_id, "withdrawal", "39", "USDT").status_code == 200
    assert move(ledger_api, account_id, "withdrawal", "1", "BTC").status_code == 200
    assert ledger.positions(account_id)["BTCUSDT"].quantity == 1


@pytest.mark.parametrize("amount", ["0", "-1", "NaN", "Infinity"])
def test_amounts_that_are_not_positive_are_refused(
    amount: str, ledger_api: str, account_id: UUID
) -> None:
    assert move(ledger_api, account_id, "deposit", amount, "SGD").status_code == 422
    assert convert(ledger_api, account_id, "1", "SGD", amount, "USD").status_code == 422


def test_every_traded_asset_can_be_funded() -> None:
    assert {asset for pair in ASSETS.values() for asset in pair} <= set(
        get_args(FundingAsset.__value__)
    )


def test_entry_names_who_recorded_it_and_the_request_it_came_from(
    ledger: LedgerService, ledger_api: str, account_id: UUID
) -> None:
    creators = [f"user:{uuid4()}", f"user:{uuid4()}"]
    event_ids = [str(uuid4()), str(uuid4())]
    deposit = {"kind": "deposit", "amount": "10", "asset": "SGD"}
    conversion = {"from_asset": "SGD", "from_amount": "1", "to_asset": "USD", "rate": "0.75"}
    for what, body, creator, event_id in zip(
        ("cash-movements", "fx-conversions"),
        (deposit, conversion),
        creators,
        event_ids,
        strict=True,
    ):
        booked = record(ledger_api, account_id, what, **body, created_by=creator, event_id=event_id)
        assert booked.status_code == 200, booked.text

    recorded = ledger.query(
        """
        SELECT created_by, source_event_id::text FROM journal_entries
        WHERE owner_account_id = %s ORDER BY id
        """,
        account_id,
    )
    assert recorded == list(zip(creators, event_ids, strict=True))


@pytest.mark.parametrize("creator", ["", "  "])
def test_cash_movement_without_a_creator_is_refused(
    creator: str, ledger: LedgerService, ledger_api: str, account_id: UUID
) -> None:
    body = {"kind": "deposit", "amount": "10", "asset": "SGD", "created_by": creator}

    assert record(ledger_api, account_id, "cash-movements", **body).status_code == 422
    assert ledger.entry_count(account_id) == 0
