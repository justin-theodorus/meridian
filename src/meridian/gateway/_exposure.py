"""Exposure: what an Account holds and has on order in one symbol (ADR 0004).

`lock_exposure` holds the row until the transaction ends, so Orders in one symbol are checked one
after another. Take it after the Order's own lock and before recording any outbox event.
"""

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, localcontext
from uuid import UUID

from psycopg.rows import class_row

from meridian.gateway.database import Connection
from meridian.gateway.marks import MarkSource
from meridian.gateway.venue import Side, Symbol

# Singapore has no daylight saving time.
_SINGAPORE = timezone(timedelta(hours=8))
# Holds the product of two amounts of 18 digits, which Decimal's default of 28 would round.
EXACT_PRECISION = 60
_ZERO = Decimal(0)


def trading_day_of(moment: datetime) -> date:
    """The Trading day `moment` falls in, which starts at 00:00 Singapore time."""
    return moment.astimezone(_SINGAPORE).date()


def start_of_trading_day(moment: datetime) -> datetime:
    return datetime.combine(trading_day_of(moment), time(), _SINGAPORE)


@dataclass(frozen=True, slots=True)
class _Holding:
    quantity: Decimal
    average_cost: Decimal

    def traded(self, signed: Decimal, price: Decimal) -> "tuple[_Holding, Decimal]":
        """The holding after buying `signed`, or selling if negative, and what that realized."""
        with localcontext(prec=EXACT_PRECISION):
            quantity = self.quantity + signed
            is_closing = self.quantity * signed < 0
            closed = min(abs(signed), abs(self.quantity)) if is_closing else _ZERO
            gain = (price - self.average_cost) * closed * (1 if self.quantity > 0 else -1)
            if quantity == 0:
                average_cost = _ZERO
            elif not is_closing:
                cost = abs(self.quantity) * self.average_cost + abs(signed) * price
                average_cost = cost / abs(quantity)
            elif abs(signed) > abs(self.quantity):
                average_cost = price
            else:
                average_cost = self.average_cost
        return _Holding(quantity, average_cost), gain

    def unrealized_pnl(self, price: Decimal | None) -> Decimal:
        if self.quantity == 0 or price is None:
            return _ZERO
        with localcontext(prec=EXACT_PRECISION):
            return (price - self.average_cost) * self.quantity


@dataclass(frozen=True, slots=True)
class Exposure:
    symbol: Symbol
    position_qty: Decimal
    open_buy_qty: Decimal
    open_sell_qty: Decimal
    average_cost: Decimal
    realized_pnl_today: Decimal
    trading_day: date | None
    """The day of the latest fill, which `realized_pnl_today` and the opening position are of."""
    last_fill_price: Decimal | None
    opening_position_qty: Decimal
    """The position when `trading_day` began."""
    opening_average_cost: Decimal

    def with_opened(self, side: Side, quantity: Decimal) -> "Exposure":
        """Count `quantity` of an Order as open; a negative one is no longer open."""
        if side is Side.BUY:
            return replace(self, open_buy_qty=self.open_buy_qty + quantity)
        return replace(self, open_sell_qty=self.open_sell_qty + quantity)

    def with_fill(
        self, side: Side, price: Decimal, quantity: Decimal, filled_at: datetime
    ) -> "Exposure":
        """Move `quantity` from open to the position, measuring what it closes at Average cost.

        Fees are left out, because a Venue may charge them in any Asset.
        """
        signed = quantity if side is Side.BUY else -quantity
        position, gain = self._position.traded(signed, price)
        day = trading_day_of(filled_at)
        opening, realized = self._opening, self.realized_pnl_today
        if self.trading_day is None or day > self.trading_day:
            opening, realized = self._position, _ZERO
        elif day < self.trading_day:  # Reported late, so today began after it.
            day = self.trading_day
            opening, gain_before_today = opening.traded(signed, price)
            gain -= gain_before_today
        return replace(
            self.with_opened(side, -quantity),
            position_qty=position.quantity,
            average_cost=position.average_cost,
            realized_pnl_today=realized + gain,
            trading_day=day,
            last_fill_price=price,
            opening_position_qty=opening.quantity,
            opening_average_cost=opening.average_cost,
        )

    def after_venue_reset(self, today: date, marks: MarkSource) -> "Exposure":
        """Without a position, as when the Account was opened with a Venue grant.

        Open Orders end one by one. The wiped position counts as closed at the Mid, so that a Venue
        reset does not change the Daily loss, and neither lifts nor triggers its limit.
        """
        has_traded = self._has_traded_since(today)
        opening = self._opening if has_traded else self._position
        with localcontext(prec=EXACT_PRECISION):
            realized = self.realized_pnl(today) + self.unrealized_pnl(marks.mid(self.symbol))
        return replace(
            self,
            position_qty=_ZERO,
            average_cost=_ZERO,
            realized_pnl_today=realized,
            trading_day=self.trading_day if has_traded else today,
            opening_position_qty=opening.quantity,
            opening_average_cost=opening.average_cost,
        )

    def _has_traded_since(self, today: date) -> bool:
        # A Venue's clock may be slightly ahead, so its fills can already carry the next day.
        return self.trading_day is not None and self.trading_day >= today

    @property
    def _position(self) -> _Holding:
        return _Holding(self.position_qty, self.average_cost)

    @property
    def _opening(self) -> _Holding:
        return _Holding(self.opening_position_qty, self.opening_average_cost)

    def daily_pnl(self, today: date, marks: MarkSource) -> Decimal:
        """What the symbol gained since the Trading day `today` began, without fees.

        That is realized plus unrealized P&L, both against Average cost, less the unrealized P&L at
        00:00. A position held overnight therefore counts from the Mid at 00:00, whether it is still
        open or was closed today. While that Mid is not known, it counts from Average cost.
        """
        # Without a fill today, the day began with the position as it is.
        opening = self._opening if self._has_traded_since(today) else self._position
        with localcontext(prec=EXACT_PRECISION):
            return (
                self.realized_pnl(today)
                + self.unrealized_pnl(marks.mid(self.symbol))
                - opening.unrealized_pnl(marks.opening_mid(self.symbol, today))
            )

    def realized_pnl(self, today: date) -> Decimal:
        return self.realized_pnl_today if self._has_traded_since(today) else _ZERO

    def unrealized_pnl(self, mid: Decimal | None) -> Decimal:
        """Against Average cost, whenever the position was opened."""
        return self._position.unrealized_pnl(self.valuation_price(mid))

    def valuation_price(self, mid: Decimal | None) -> Decimal | None:
        """The Mid, or the Account's last fill price while there is none."""
        return self.last_fill_price if mid is None else mid

    @property
    def is_unused(self) -> bool:
        """Whether every Order in the symbol was rejected, which leaves a row all the same."""
        return self.last_fill_price is None and not self.open_buy_qty and not self.open_sell_qty


_COLUMNS = """symbol, position_qty, open_buy_qty, open_sell_qty, average_cost, realized_pnl_today,
    trading_day, last_fill_price, opening_position_qty, opening_average_cost"""


async def lock_exposure(connection: Connection, account_id: UUID, symbol: Symbol) -> Exposure:
    await connection.execute(
        "INSERT INTO exposures (account_id, symbol) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (account_id, symbol.value),
    )
    cursor = connection.cursor(row_factory=class_row(Exposure))
    await cursor.execute(
        f"SELECT {_COLUMNS} FROM exposures WHERE account_id = %s AND symbol = %s FOR UPDATE",
        (account_id, symbol.value),
    )
    exposure = await cursor.fetchone()
    if exposure is None:
        raise RuntimeError("the Exposure was not found")
    return replace(exposure, symbol=Symbol(exposure.symbol))


async def read_exposures(connection: Connection, account_id: UUID) -> list[Exposure]:
    cursor = connection.cursor(row_factory=class_row(Exposure))
    await cursor.execute(f"SELECT {_COLUMNS} FROM exposures WHERE account_id = %s", (account_id,))
    return [replace(row, symbol=Symbol(row.symbol)) for row in await cursor.fetchall()]


async def lock_exposures(connection: Connection, account_id: UUID) -> list[Exposure]:
    """Lock the Exposure in every symbol the Account has one in."""
    cursor = connection.cursor(row_factory=class_row(Exposure))
    await cursor.execute(
        f"SELECT {_COLUMNS} FROM exposures WHERE account_id = %s ORDER BY symbol FOR UPDATE",
        (account_id,),
    )
    return [replace(row, symbol=Symbol(row.symbol)) for row in await cursor.fetchall()]


async def save_exposure(connection: Connection, account_id: UUID, exposure: Exposure) -> None:
    await connection.execute(
        """
        UPDATE exposures SET position_qty = %s, open_buy_qty = %s, open_sell_qty = %s,
            average_cost = %s, realized_pnl_today = %s, trading_day = %s, last_fill_price = %s,
            opening_position_qty = %s, opening_average_cost = %s, updated_at = now()
        WHERE account_id = %s AND symbol = %s
        """,
        (
            exposure.position_qty,
            exposure.open_buy_qty,
            exposure.open_sell_qty,
            exposure.average_cost,
            exposure.realized_pnl_today,
            exposure.trading_day,
            exposure.last_fill_price,
            exposure.opening_position_qty,
            exposure.opening_average_cost,
            account_id,
            exposure.symbol.value,
        ),
    )
