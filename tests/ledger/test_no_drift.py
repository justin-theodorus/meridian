"""Whatever the Venue, the bus and the User do to an Account, the books do not drift (LG-10)."""

from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from fractions import Fraction
from uuid import UUID, uuid4

import httpx
from hypothesis import given, settings
from hypothesis import strategies as st

from meridian.bus import BusEvent, FillEvent, VenueGrantEvent, VenueResetEvent

from .service import LedgerService, fill, grant, reset
from .service import periods as booked_periods

SATOSHI = Decimal("0.00000001")
ROUNDING = Fraction(1, 10**11)
amounts = st.integers(1, 10**12).map(lambda units: units * SATOSHI)
rates = st.builds(
    lambda units, scale: Decimal(units).scaleb(-scale), st.integers(1, 10**9), st.integers(0, 18)
)
funding_assets = st.sampled_from(["SGD", "IDR", "USDT", "BTC"])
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
class Record:
    """A Cash movement or FX conversion that a User tries to record."""

    account_id: UUID
    path: str
    fields: dict[str, str]
    out: tuple[str, Decimal] | None
    into: tuple[str, Decimal] | None
    event_id: UUID = field(default_factory=uuid4)

    def send(self, ledger_api: str) -> int:
        body = {"event_id": str(self.event_id), "created_by": "test", **self.fields}
        return httpx.post(
            f"{ledger_api}/accounts/{self.account_id}/{self.path}", json=body
        ).status_code


@st.composite
def records(draw: st.DrawFn, account_id: UUID) -> Record:
    asset, amount = draw(funding_assets), draw(amounts)
    kind = draw(st.sampled_from(["deposit", "withdrawal", "conversion"]))
    if kind != "conversion":
        moved = (asset, amount)
        out, into = (None, moved) if kind == "deposit" else (moved, None)
        fields = {"kind": kind, "asset": asset, "amount": f"{amount:f}"}
        return Record(account_id, "cash-movements", fields, out, into)
    to_asset, rate = draw(funding_assets.filter(lambda other: other != asset)), draw(rates)
    fields = {
        "from_asset": asset,
        "from_amount": f"{amount:f}",
        "to_asset": to_asset,
        "rate": f"{rate:f}",
    }
    with localcontext(prec=200):
        into = (to_asset, amount * rate)
    return Record(account_id, "fx-conversions", fields, (asset, amount), into)


type Step = BusEvent | Record


@dataclass(frozen=True)
class Period:
    """What happened to an Account between two Venue resets."""

    opening: VenueGrantEvent | VenueResetEvent | None
    fills: list[FillEvent]
    records: list[Record] = field(default_factory=list)
    """Only for an Account without a Venue grant."""

    def steps(self) -> list[Step]:
        opening = [] if self.opening is None else [self.opening]
        return [*opening, *self.fills, *self.records]

    def shuffled(self, draw: st.DrawFn) -> list[Step]:
        """The opening and then the others, in any order."""
        others: list[Step] = [*self.fills, *self.records]
        opening = [] if self.opening is None else [self.opening]
        return [*opening, *draw(st.permutations(others))]


@st.composite
def periods_of_one_account(draw: st.DrawFn) -> list[Period]:
    """One period for an Account without a Venue grant, else one more than it has Venue resets."""
    account_id = uuid4()
    fills = st.lists(fills_of_one_order(account_id), max_size=4).map(
        lambda orders: [each for order in orders for each in order]
    )
    if draw(st.booleans()):
        return [Period(None, draw(fills), draw(st.lists(records(account_id), max_size=6)))]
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
def deliveries(draw: st.DrawFn) -> tuple[list[list[Period]], list[Step]]:
    """Each Account's periods, and what the bus delivers and Users record.

    Accounts interleave, fills and records come in any order within their period, and any step is
    repeated at any later point. A Venue grant or reset keeps its place, because the first
    deliveries of one Account's events are in order and what a reset wipes depends on that.
    """
    accounts = draw(st.lists(periods_of_one_account(), min_size=1, max_size=3))
    streams = [
        iter([each for period in periods for each in period.shuffled(draw)]) for periods in accounts
    ]
    turns = [
        number
        for number, periods in enumerate(accounts)
        for period in periods
        for _ in period.steps()
    ]
    delivered = [next(streams[number]) for number in draw(st.permutations(turns))]
    for repeated in draw(st.lists(st.sampled_from(delivered), max_size=15)) if delivered else []:
        first = delivered.index(repeated)
        delivered.insert(draw(st.integers(first + 1, len(delivered))), repeated)
    return accounts, delivered


def expected_balances(steps: list[Step]) -> dict[str, Decimal]:
    balances: dict[str, Decimal] = {}

    def move(asset: str, amount: Decimal) -> None:
        balances[asset] = balances.get(asset, Decimal(0)) + amount

    with localcontext(prec=200):
        for each in steps:
            match each:
                case VenueGrantEvent() | VenueResetEvent():
                    balances = dict(each.balances)
                case FillEvent():
                    sign = 1 if each.side == "BUY" else -1
                    move(each.symbol.removesuffix("USDT"), sign * each.quantity)
                    move("USDT", -sign * each.quantity * each.price)
                    if each.fee:
                        move(each.fee_asset, -each.fee)
                case Record():
                    if each.out:
                        move(each.out[0], -each.out[1])
                    if each.into:
                        move(*each.into)
    return balances


def carry_out(ledger: LedgerService, ledger_api: str, steps: list[Step]) -> list[Step]:
    """Take each Account's steps in this order, and return what must be booked, without repeats.

    Checks that exactly the records are refused that would take out more than there is.
    """
    booked: dict[UUID, Step] = {}
    waiting: list[BusEvent] = []
    for each in steps:
        if not isinstance(each, Record):
            waiting.append(each)
            booked.setdefault(each.event_id, each)
            continue
        own = [step for step in booked.values() if step.account_id == each.account_id]
        is_accepted = True
        if each.event_id not in booked and each.out is not None:
            # Waiting for the bus is slow, and only this answer depends on what is booked so far.
            if any(event.account_id == each.account_id for event in waiting):
                ledger.book(waiting)
                waiting = []
            asset, amount = each.out
            is_accepted = expected_balances(own).get(asset, 0) >= amount
        assert each.send(ledger_api) == (200 if is_accepted else 409)
        if is_accepted:
            booked.setdefault(each.event_id, each)
    ledger.book(waiting)
    return list(booked.values())


@settings(max_examples=50, deadline=None)
@given(deliveries())
def test_books_do_not_drift_after_funding_resets_and_repeated_and_reordered_deliveries(
    ledger: LedgerService, ledger_api: str, stream: tuple[list[list[Period]], list[Step]]
) -> None:
    accounts, delivered = stream

    booked = carry_out(ledger, ledger_api, delivered)

    for periods in accounts:
        steps = [each for period in periods for each in period.steps()]
        if steps:
            account_id = steps[0].account_id
            own = [each for each in booked if each.account_id == account_id]
            assert without_zeros(ledger.holdings(account_id)) == without_zeros(
                expected_balances(own)
            )
            assert ledger.entry_count(account_id) == len(own)
            assert_books_match(ledger, account_id, periods)
            assert_average_cost(ledger, account_id, own)


def assert_books_match(ledger: LedgerService, account_id: UUID, periods: list[Period]) -> None:
    current = periods[-1]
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


def assert_average_cost(ledger: LedgerService, account_id: UUID, booked: list[Step]) -> None:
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
