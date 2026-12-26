"""Whatever the bus does to a random stream of fills, the books match the Venue's (LG-10)."""

from decimal import Decimal
from uuid import UUID, uuid4

from hypothesis import given, settings
from hypothesis import strategies as st

from meridian.bus import FillEvent

from .service import LedgerService, fill

SATOSHI = Decimal("0.00000001")
amounts = st.integers(1, 10**12).map(lambda units: units * SATOSHI)
fees = st.integers(-(10**8), 10**9).map(lambda units: units * SATOSHI)


@st.composite
def fills_of_one_order(draw: st.DrawFn, account_id: UUID) -> list[FillEvent]:
    symbol = draw(st.sampled_from(["BTCUSDT", "ETHUSDT"]))
    side = draw(st.sampled_from(["BUY", "SELL"]))
    partial_fills = draw(st.lists(st.tuples(amounts, amounts, fees), min_size=1, max_size=4))
    return [
        fill(
            account_id,
            side,
            f"{quantity:f}",
            f"{price:f}",
            symbol=symbol,
            fee=f"{fee:f}",
            fee_asset=draw(st.sampled_from(["USDT", "BTC", "ETH", "BNB"])),
        )
        for quantity, price, fee in partial_fills
    ]


@st.composite
def fills_of_one_account(draw: st.DrawFn) -> list[FillEvent]:
    orders = draw(st.lists(fills_of_one_order(uuid4()), min_size=1, max_size=5))
    return [each for order in orders for each in order]


@st.composite
def deliveries(draw: st.DrawFn) -> tuple[list[list[FillEvent]], list[FillEvent]]:
    """Each Account's fills at the Venue, and what the bus delivers: repeated and in any order."""
    accounts = draw(st.lists(fills_of_one_account(), min_size=1, max_size=3))
    fills = [each for account in accounts for each in account]
    repeated = draw(st.lists(st.sampled_from(fills), max_size=15))
    return accounts, draw(st.permutations([*fills, *repeated]))


def venue_balances(fills: list[FillEvent]) -> dict[str, Decimal]:
    balances: dict[str, Decimal] = {}

    def move(asset: str, amount: Decimal) -> None:
        balances[asset] = balances.get(asset, Decimal(0)) + amount

    for each in fills:
        sign = 1 if each.side == "BUY" else -1
        move(each.symbol.removesuffix("USDT"), sign * each.quantity)
        move("USDT", -sign * each.quantity * each.price)
        if each.fee:
            move(each.fee_asset, -each.fee)
    return balances


@settings(max_examples=50, deadline=None)
@given(deliveries())
def test_books_match_the_venue_after_repeated_and_reordered_deliveries(
    ledger: LedgerService, stream: tuple[list[list[FillEvent]], list[FillEvent]]
) -> None:
    accounts, delivered = stream

    ledger.book(delivered)

    for fills in accounts:
        assert_books_match(ledger, fills)


def assert_books_match(ledger: LedgerService, fills: list[FillEvent]) -> None:
    account_id = fills[0].account_id
    assert ledger.holdings(account_id) == venue_balances(fills)
    assert ledger.entry_count(account_id) == len(fills)
    unbalanced = ledger.query(
        """
        SELECT entry_id, asset, sum(amount) FROM postings WHERE owner_account_id = %s
        GROUP BY entry_id, asset HAVING sum(amount) <> 0
        """,
        account_id,
    )
    assert unbalanced == []
    for symbol, position in ledger.positions(account_id).items():
        assert position.quantity == sum(
            each.quantity if each.side == "BUY" else -each.quantity
            for each in fills
            if each.symbol == symbol
        )
    # Everything paid and received is either realized or still in the cost of an open position.
    assert ledger.balances(account_id)["USDT"].realized_pnl == venue_balances(
        [each.model_copy(update={"fee": Decimal(0)}) for each in fills]
    )["USDT"] + ledger.open_cost(account_id)
