"""Whatever the Venue and the bus do to an Account, the books match the Venue's (LG-10)."""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from uuid import UUID, uuid4

from hypothesis import given, settings
from hypothesis import strategies as st

from meridian.bus import BusEvent, FillEvent, VenueGrantEvent, VenueResetEvent

from .service import LedgerService, fill, grant, reset
from .service import periods as booked_periods

SATOSHI = Decimal("0.00000001")
ROUNDING = Fraction(1, 10**11)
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


@dataclass(frozen=True)
class Period:
    """What a Venue did to an Account between two Venue resets."""

    opening: VenueGrantEvent | VenueResetEvent | None
    fills: list[FillEvent]

    def events(self, fills: list[FillEvent] | None = None) -> list[BusEvent]:
        """The opening and then the fills, in another order if given."""
        opening = [] if self.opening is None else [self.opening]
        return [*opening, *(self.fills if fills is None else fills)]


@st.composite
def periods_of_one_account(draw: st.DrawFn) -> list[Period]:
    """One period for an Account without a Venue grant, else one more than it has Venue resets."""
    account_id = uuid4()
    fills = st.lists(fills_of_one_order(account_id), max_size=4).map(
        lambda orders: [each for order in orders for each in order]
    )
    if draw(st.booleans()):
        return [Period(None, draw(fills))]
    balances = st.dictionaries(
        st.sampled_from(["USDT", "BTC", "ETH", "BNB"]),
        amounts.map(lambda amount: f"{amount:f}"),
        min_size=1,
    )
    openings = [grant(account_id, **draw(balances))] + [
        reset(account_id, **draw(balances)) for _ in range(draw(st.integers(0, 2)))
    ]
    return [Period(opening, draw(fills)) for opening in openings]


@st.composite
def deliveries(draw: st.DrawFn) -> tuple[list[list[Period]], list[BusEvent]]:
    """Each Account's periods at the Venue, and what the bus delivers.

    Accounts interleave, fills come in any order within their period, and any event is repeated at
    any later point. A Venue grant or reset keeps its place, because the first deliveries of one
    Account's events are in order and what a reset wipes depends on that.
    """
    accounts = draw(st.lists(periods_of_one_account(), min_size=1, max_size=3))
    streams = [
        iter(
            [
                each
                for period in periods
                for each in period.events(draw(st.permutations(period.fills)))
            ]
        )
        for periods in accounts
    ]
    turns = [
        number
        for number, periods in enumerate(accounts)
        for period in periods
        for _ in period.events()
    ]
    delivered = [next(streams[number]) for number in draw(st.permutations(turns))]
    for repeated in draw(st.lists(st.sampled_from(delivered), max_size=15)) if delivered else []:
        first = delivered.index(repeated)
        delivered.insert(draw(st.integers(first + 1, len(delivered))), repeated)
    return accounts, delivered


def venue_balances(period: Period) -> dict[str, Decimal]:
    balances = dict(period.opening.balances) if period.opening else {}

    def move(asset: str, amount: Decimal) -> None:
        balances[asset] = balances.get(asset, Decimal(0)) + amount

    for each in period.fills:
        sign = 1 if each.side == "BUY" else -1
        move(each.symbol.removesuffix("USDT"), sign * each.quantity)
        move("USDT", -sign * each.quantity * each.price)
        if each.fee:
            move(each.fee_asset, -each.fee)
    return balances


@settings(max_examples=50, deadline=None)
@given(deliveries())
def test_books_match_the_venue_after_resets_and_repeated_and_reordered_deliveries(
    ledger: LedgerService, stream: tuple[list[list[Period]], list[BusEvent]]
) -> None:
    accounts, delivered = stream

    ledger.book(delivered)

    for periods in accounts:
        events = [each for period in periods for each in period.events()]
        if events:
            account_id = events[0].account_id
            assert_books_match(ledger, account_id, periods)
            assert ledger.entry_count(account_id) == len(events)
            booked = {each.event_id: each for each in delivered if each in events}
            assert_average_cost(ledger, account_id, list(booked.values()))


def assert_books_match(ledger: LedgerService, account_id: UUID, periods: list[Period]) -> None:
    current = periods[-1]
    assert without_zeros(ledger.holdings(account_id)) == without_zeros(venue_balances(current))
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
            for each in current.fills
            if each.symbol == symbol
        )
    assert_clearing_matches_positions(ledger, account_id)
    if current.opening is not None:
        assert [sorted(fills) for _, _, fills in booked_periods(ledger, account_id)] == [
            sorted(each.venue_fill_id for each in period.fills) for period in periods
        ]


def assert_clearing_matches_positions(ledger: LedgerService, account_id: UUID) -> None:
    """Trading clearing holds minus each open position, and what the positions cost."""
    clearing = dict(
        ledger.query(
            """
            SELECT a.asset, sum(p.amount)
            FROM ledger_accounts a JOIN postings p ON p.ledger_account_id = a.id
            WHERE a.owner_account_id = %s AND a.kind = 'trading_clearing' GROUP BY a.asset
            """,
            account_id,
        )
    )
    positions = ledger.query(
        "SELECT symbol, quantity, cost FROM positions WHERE owner_account_id = %s", account_id
    )
    cost = sum(Fraction(each) for _, _, each in positions)
    assert abs(Fraction(clearing.pop("USDT", 0)) - cost) < ROUNDING
    assert clearing == {symbol.removesuffix("USDT"): -quantity for symbol, quantity, _ in positions}


def without_zeros(balances: dict[str, Decimal]) -> dict[str, Decimal]:
    return {asset: amount for asset, amount in balances.items() if amount}


def assert_average_cost(ledger: LedgerService, account_id: UUID, booked: list[BusEvent]) -> None:
    """Work out Average cost and realized P&L again, in exact fractions and the order booked."""
    held: dict[str, Fraction] = {}
    average: dict[str, Fraction] = {}
    realized_pnl = Fraction(0)
    for each in booked:
        if isinstance(each, VenueResetEvent):
            held.clear()
        if not isinstance(each, FillEvent):
            continue
        before = held.get(each.symbol, Fraction(0))
        quantity, price = Fraction(each.quantity), Fraction(each.price)
        after = before + (quantity if each.side == "BUY" else -quantity)
        if before * after < 0 or before == 0:
            realized_pnl += before * (price - average.get(each.symbol, price))
            average[each.symbol] = price
        elif abs(after) > abs(before):
            cost = abs(before) * average[each.symbol] + quantity * price
            average[each.symbol] = cost / abs(after)
        else:
            realized_pnl += (before - after) * (price - average[each.symbol])
        held[each.symbol] = after

    quote = ledger.balances(account_id).get("USDT")
    booked_pnl = quote.realized_pnl if quote else 0
    assert abs(Fraction(booked_pnl) - realized_pnl) < ROUNDING
    for symbol, position in ledger.positions(account_id).items():
        if position.average_cost is None:
            assert held.get(symbol, 0) == 0
        else:
            # The cost is what gets rounded, so the error shrinks with the quantity.
            cost_error = (Fraction(position.average_cost) - average[symbol]) * held[symbol]
            assert abs(cost_error) < ROUNDING
