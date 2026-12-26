"""Tells a Venue reset of the Binance testnet from everything that merely looks like one.

A reset wipes every order, open or not, and grants fresh balances. The testnet announces none, and
otherwise forgets no order that is open or was filled. So a reset is what makes it answer that it
has no such order as the oldest that it must know. Its lookups can lag, hence the second look, and
the balances must bear it out.
"""

import asyncio
import logging
from collections.abc import Callable, Iterable
from itertools import batched
from uuid import UUID

from meridian.gateway._account_reader import AccountReader, AccountRecord
from meridian.gateway.binance_testnet import BinanceTestnet, Holdings, OrderReport
from meridian.gateway.venue import ResetReported, VenueCredentials, VenueOrder, VenueOrderRef

SECOND_LOOK_SECONDS = 10.0
LOOKUPS_PER_SECOND = 10
"""Binance allows about 25 per second, which submits and cancels of every Account share."""

logger = logging.getLogger(__name__)


async def find_reset(
    testnet: BinanceTestnet,
    accounts: AccountReader,
    account_id: UUID,
    *,
    is_settled: Callable[[VenueOrderRef], bool],
) -> ResetReported | None:
    """Report a Venue reset since the Account's latest Venue grant, if there was one.

    None also stands for one that cannot be told yet. Asking again later settles that. `is_settled`
    says whether an Order's submit can no longer arrive.
    """
    oldest = await accounts.oldest_placed_order(account_id)
    if oldest is None:
        return None
    credentials = await accounts.credentials(account_id)
    if (await _look_up(testnet, credentials, [oldest]))[oldest.ref] is not None:
        return None
    missing_before = await _missing_orders(testnet, credentials, accounts, account_id)
    await asyncio.sleep(SECOND_LOOK_SECONDS)

    # In this order: a fill that is in the balances but not in the record shows in the lookups.
    record = await accounts.read_record(account_id)
    holdings = await testnet.holdings(credentials)
    found = await _look_up(
        testnet, credentials, [oldest, *(each.order for each in record.open_orders)]
    )
    if found[oldest.ref] is not None:
        return None
    lost = _lost_orders(record, found, missing_before, is_settled)
    if lost is None:
        logger.info("Account %s: some Orders may just be new; looking again", account_id)
        return None
    if _lacks_fills(record, found):
        logger.info("Account %s: fills are yet to be recorded; looking again", account_id)
        return None
    if not _are_fresh(holdings, record, has_open_orders=any(found.values())):
        logger.error(
            "Account %s: the testnet does not know its Orders, but its balances show no Venue "
            "reset; looking again",
            account_id,
        )
        return None
    return ResetReported(
        account_id=account_id,
        balances=holdings.totals,
        lost=lost,
        kept=frozenset(each.order.ref for each in record.open_orders) - lost,
        previous_grant=record.grant_id,
        fill_count=record.fill_count,
    )


def _lost_orders(
    record: AccountRecord,
    found: dict[VenueOrderRef, OrderReport | None],
    missing_before: dict[VenueOrderRef, bool],
    is_settled: Callable[[VenueOrderRef], bool],
) -> frozenset[VenueOrderRef] | None:
    """The open Orders that are gone. None if one that is missing may just be new."""
    missing = {
        each.order.ref: each.is_acknowledged
        for each in record.open_orders
        if found[each.order.ref] is None
    }
    # The rest were submitted since the first look, and are still on their way.
    lost = {ref for ref, is_known in missing.items() if is_known or ref in missing_before}
    was_missing_all_along = all(missing_before.get(ref) == missing[ref] for ref in lost)
    can_still_arrive = any(not missing[ref] and not is_settled(ref) for ref in lost)
    return frozenset(lost) if was_missing_all_along and not can_still_arrive else None


async def _missing_orders(
    testnet: BinanceTestnet,
    credentials: VenueCredentials,
    accounts: AccountReader,
    account_id: UUID,
) -> dict[VenueOrderRef, bool]:
    """The open Orders that the testnet does not know, and whether each was acknowledged."""
    open_orders = (await accounts.read_record(account_id)).open_orders
    found = await _look_up(testnet, credentials, [each.order for each in open_orders])
    return {
        each.order.ref: each.is_acknowledged
        for each in open_orders
        if found[each.order.ref] is None
    }


async def _look_up(
    testnet: BinanceTestnet, credentials: VenueCredentials, orders: Iterable[VenueOrder]
) -> dict[VenueOrderRef, OrderReport | None]:
    wanted = {order.ref: order.symbol for order in orders}
    reports: dict[VenueOrderRef, OrderReport | None] = {}
    for batch in batched(wanted.items(), LOOKUPS_PER_SECOND, strict=False):
        if reports:
            await asyncio.sleep(1)
        found = await asyncio.gather(
            *(
                testnet.find_order(credentials, symbol, ref.venue_client_order_id)
                for ref, symbol in batch
            )
        )
        reports |= {ref: report for (ref, _), report in zip(batch, found, strict=True)}
    return reports


def _lacks_fills(record: AccountRecord, found: dict[VenueOrderRef, OrderReport | None]) -> bool:
    # Only open Orders can lack one: the route records every fill of an Order before its end.
    return any(
        report is not None and report.executed_quantity != each.filled_quantity
        for each in record.open_orders
        for report in [found[each.order.ref]]
    )


def _are_fresh(holdings: Holdings, record: AccountRecord, *, has_open_orders: bool) -> bool:
    """Whether the balances can be a new Venue grant, with or without fills since."""
    if not holdings.totals:
        return False  # The orders are wiped, but the new grant is yet to come.
    if holdings.has_locked and not has_open_orders:
        return False  # The Orders that seem to be gone still lock them.
    # Fills that come to nothing, or none at all, leave nothing to tell the balances apart by.
    return not record.traded or holdings.totals != record.expected_balances
