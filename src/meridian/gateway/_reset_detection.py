"""Tells a Venue reset of the Binance testnet from everything that merely looks like one.

A reset wipes every order, open or not, and grants fresh balances. The testnet announces none, and
otherwise forgets no order that is open or was filled. So a reset is what makes it answer that it
has no such order as the oldest that it must know. Its lookups can lag, hence the second look, and
the balances must bear it out.
"""

import asyncio
import logging
from collections.abc import Iterable
from uuid import UUID

from meridian.gateway._account_reader import AccountReader, AccountRecord
from meridian.gateway.binance_testnet import BinanceTestnet, Holdings, OrderReport
from meridian.gateway.venue import ResetReported, VenueCredentials, VenueOrder, VenueOrderRef

SECOND_LOOK_SECONDS = 10.0

logger = logging.getLogger(__name__)


async def find_reset(
    testnet: BinanceTestnet, accounts: AccountReader, account_id: UUID
) -> ResetReported | None:
    """Report a Venue reset since the Account's latest Venue grant, if there was one.

    None also stands for one that cannot be told yet. Asking again later settles that.
    """
    oldest = await accounts.oldest_placed_order(account_id)
    if oldest is None:
        return None
    credentials = await accounts.credentials(account_id)
    if (await _look_up(testnet, credentials, [oldest]))[oldest.ref] is not None:
        return None
    first_look = await _look_up(testnet, credentials, await accounts.open_orders(account_id))
    await asyncio.sleep(SECOND_LOOK_SECONDS)

    # In this order: a fill that is in the balances but not in the record shows in the lookups.
    record = await accounts.record(account_id)
    holdings = await testnet.holdings(credentials)
    found = await _look_up(
        testnet, credentials, [oldest, *(each.order for each in record.open_orders)]
    )
    if found[oldest.ref] is not None:
        return None
    lost = {
        each.order.ref
        for each in record.open_orders
        if each.is_acknowledged and found[each.order.ref] is None
    }
    if not all(ref in first_look and first_look[ref] is None for ref in lost):
        logger.info("Account %s: an Order went missing only just now; looking again", account_id)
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
        lost=frozenset(lost),
        kept=frozenset(each.order.ref for each in record.open_orders) - lost,
        previous_grant=record.grant_id,
        fill_count=record.fill_count,
    )


async def _look_up(
    testnet: BinanceTestnet, credentials: VenueCredentials, orders: Iterable[VenueOrder]
) -> dict[VenueOrderRef, OrderReport | None]:
    """At the same time, to leave little for the Account to move on in."""
    wanted = {order.ref: order.symbol for order in orders}
    reports = await asyncio.gather(
        *(
            testnet.find_order(credentials, symbol, ref.venue_client_order_id)
            for ref, symbol in wanted.items()
        )
    )
    return dict(zip(wanted, reports, strict=True))


def _lacks_fills(record: AccountRecord, found: dict[VenueOrderRef, OrderReport | None]) -> bool:
    # Only open Orders can lack one: the route records every fill of an Order before its end.
    return any(
        report is not None and report.executed_quantity != each.filled_quantity
        for each in record.open_orders
        for report in [found[each.order.ref]]
    )


def _are_fresh(holdings: Holdings, record: AccountRecord, *, has_open_orders: bool) -> bool:
    """Whether the balances can be a new Venue grant, with or without fills since."""
    if holdings.has_locked and not has_open_orders:
        return False  # The Orders that seem to be gone still lock them.
    # Fills that come to nothing, or none at all, leave nothing to tell the balances apart by.
    return not record.traded or holdings.totals != record.expected_balances
