"""Bots that keep trading through a fault, and remember every submit they made.

They use the Bot SDK's `GatewayClient`, so a submit without an answer is sent again with the same
Idempotency key. They are not strategies for `run_bot`, which stops submitting while the bus is away
and hides the Idempotency keys that the exactly-once check needs.
"""

import asyncio
import logging
import random
from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import aclosing, asynccontextmanager, suppress
from dataclasses import dataclass, field
from uuid import UUID, uuid4

import httpx

from meridian.bot import GatewayClient, SubmitUnansweredError
from meridian.engine import Side, SubmitOrder, TimeInForce

_UNITS = 10**8
_CENT = _UNITS // 100
_RESTING_PRICE_PERCENT = 90
"""Of the best bid: far enough not to fill, and near enough for the testnet's price filter."""
_REST_SECONDS = 0.5
_CANCEL_TIMEOUT_SECONDS = 10
_HURRIED_SECONDS = 0.01
"""Between two Orders of a hurried Bot, so that one the gateway limits does not flood it."""
_LEAD_SECONDS = 0.3
"""Until the hurried Bots' Orders overlap, so that there is always one under way."""
MID_ORDER_TIMEOUT_SECONDS = 30
_POLL_SECONDS = 0.002

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ChaosAccount:
    id: UUID
    api_key: str = field(repr=False)


@dataclass(slots=True)
class Submit:
    """One thing a Bot wanted to trade, however often it had to send it."""

    account_id: UUID
    idempotency_key: str
    order_id: UUID | None = None
    """What the gateway answered. None if it refused the submit or never answered."""
    is_answered: bool = False


@dataclass(frozen=True, slots=True)
class Pace:
    symbol: str
    quantity: int
    """In units of 1e-8."""
    bots_per_account: int
    orders_per_second: float
    """Of each Bot, while the gateway answers at once."""


class Bots:
    """Every Bot of a run. `submits` grows until `stop` has returned."""

    def __init__(self, gateway_url: str, accounts: Sequence[ChaosAccount], pace: Pace) -> None:
        self._gateway_url = gateway_url
        self._accounts = accounts
        self._pace = pace
        self._best_bid: int | None = None
        self._is_stopping = asyncio.Event()
        self._is_hurried = asyncio.Event()
        self._trading: list[asyncio.Task[None]] = []
        self.submits: list[Submit] = []

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        clients = [
            GatewayClient(self._gateway_url, account.id, account.api_key)
            for account in self._accounts
        ]
        market = asyncio.create_task(self._follow_market(clients[0]))
        self._trading = [
            asyncio.create_task(self._trade(account, client))
            for account, client in zip(self._accounts, clients, strict=True)
            for _ in range(self._pace.bots_per_account)
        ]
        try:
            yield
        finally:
            tasks = [market, *self._trading]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for client in clients:
                await client.__aexit__(None, None, None)

    async def stop(self) -> None:
        """Submit nothing new, and wait until every submit under way has its answer.

        Raises the first failure of a Bot, if one gave up.
        """
        self._is_stopping.set()
        await asyncio.gather(*self._trading)

    def raise_failure(self) -> None:
        for bot in self._trading:
            if bot.done() and not bot.cancelled() and (failure := bot.exception()) is not None:
                raise failure

    @property
    def answered(self) -> int:
        return sum(submit.is_answered for submit in self.submits)

    @asynccontextmanager
    async def mid_order(self) -> AsyncIterator[None]:
        """Trade without pauses, so that whatever strikes inside does so while Orders are under way.

        Docker needs far longer to kill a service than an Order needs to fill.
        """
        self._is_hurried.set()
        try:
            await asyncio.sleep(_LEAD_SECONDS)
            await self._next_submit()
            yield
        finally:
            self._is_hurried.clear()

    async def _next_submit(self) -> None:
        sent = len(self.submits)
        async with asyncio.timeout(MID_ORDER_TIMEOUT_SECONDS):
            while len(self.submits) == sent:
                self.raise_failure()
                await asyncio.sleep(_POLL_SECONDS)

    async def _follow_market(self, client: GatewayClient) -> None:
        async with aclosing(client.ticks([self._pace.symbol])) as ticks:
            async for tick in ticks:
                if tick.bid is not None:
                    self._best_bid = tick.bid.price

    async def _trade(self, account: ChaosAccount, client: GatewayClient) -> None:
        """Buy, sell and place an Order that rests, in turn, so that the position stays small."""
        async with http_client(self._gateway_url, account, _CANCEL_TIMEOUT_SECONDS) as http:
            while True:
                for order in (self._market(Side.BUY), self._market(Side.SELL), self._resting()):
                    if self._is_stopping.is_set():
                        return
                    if order is None:
                        continue
                    order_id = await self._submit(account, client, order)
                    if order_id is not None and order.price is not None:
                        await self._pause(_REST_SECONDS)
                        await cancel(http, account.id, order_id)
                    # Uneven, so that the Bots do not fall into step with each other.
                    await self._pause(random.uniform(0.5, 1.5) / self._pace.orders_per_second)

    async def _pause(self, seconds: float) -> None:
        with suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                await self._is_hurried.wait()
                await asyncio.sleep(_HURRIED_SECONDS)

    async def _submit(
        self, account: ChaosAccount, client: GatewayClient, order: SubmitOrder
    ) -> UUID | None:
        submit = Submit(account.id, idempotency_key=f"chaos-{uuid4()}")
        self.submits.append(submit)
        try:
            submit.order_id = await client.submit(order, submit.idempotency_key)
        except SubmitUnansweredError as error:
            # Whether it became an Order is for the check at the end to find out.
            logger.warning("A Bot gave up on a submit: %s", error)
        submit.is_answered = True
        return submit.order_id

    def _market(self, side: Side) -> SubmitOrder:
        return SubmitOrder(
            symbol=self._pace.symbol,
            side=side,
            price=None,
            quantity=self._pace.quantity,
            time_in_force=TimeInForce.IOC,
        )

    def _resting(self) -> SubmitOrder | None:
        if self._best_bid is None:
            return None
        price = self._best_bid * _RESTING_PRICE_PERCENT // 100 // _CENT * _CENT
        return SubmitOrder(
            symbol=self._pace.symbol, side=Side.BUY, price=price, quantity=self._pace.quantity
        )


def http_client(gateway_url: str, account: ChaosAccount, timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=gateway_url,
        headers={"Authorization": f"Bearer {account.api_key}"},
        timeout=timeout,
    )


async def cancel(http: httpx.AsyncClient, account_id: UUID, order_id: UUID) -> None:
    """Request a cancel. Repeat it while the Order is open, because this gives up at once."""
    try:
        response = await http.delete(f"/v1/accounts/{account_id}/orders/{order_id}")
    except httpx.TransportError as error:
        logger.info("The cancel of Order %s failed: %r", order_id, error)
        return
    # 409: the Order has ended already.
    if response.is_error and response.status_code != httpx.codes.CONFLICT:
        logger.info("The cancel of Order %s got HTTP %d", order_id, response.status_code)


def parse_accounts(text: str) -> list[ChaosAccount]:
    """Read `<Account ID>:<API key>` pairs, separated by whitespace."""
    accounts = []
    for pair in text.split():
        account_id, separator, api_key = pair.partition(":")
        try:
            accounts.append(ChaosAccount(UUID(account_id), api_key))
        except ValueError:
            separator = ""
        if not separator or not api_key:
            # Not echoed, because it may hold a key.
            raise ValueError("every Account must be given as <Account ID>:<API key>") from None
    if not accounts:
        raise ValueError("there is no Account to trade for")
    _refuse_repeats([account.id for account in accounts])
    return accounts


def _refuse_repeats(account_ids: Collection[UUID]) -> None:
    if len(set(account_ids)) != len(account_ids):
        raise ValueError("an Account is named twice")
