"""Exposure: what an Account holds and has on order in one symbol (ADR 0004).

`lock_exposure` holds the row until the transaction ends, so Orders in one symbol are checked one
after another. Take it after the Order's own lock and before recording any outbox event.
"""

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
from uuid import UUID

from psycopg.rows import class_row

from meridian.gateway.database import Connection
from meridian.gateway.venue import Side, Symbol

# Singapore has no daylight saving time.
_SINGAPORE = timezone(timedelta(hours=8))
# Holds the product of two amounts of 18 digits, which Decimal's default of 28 would round.
EXACT_PRECISION = 60
_ZERO = Decimal(0)


def trading_day_of(moment: datetime) -> date:
    """The Trading day `moment` falls in, which starts at 00:00 Singapore time."""
    return moment.astimezone(_SINGAPORE).date()


@dataclass(frozen=True, slots=True)
class Exposure:
    symbol: Symbol
    position_qty: Decimal
    open_buy_qty: Decimal
    open_sell_qty: Decimal
    average_cost: Decimal
    realized_pnl_today: Decimal
    trading_day: date | None
    last_fill_price: Decimal | None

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
        held = self.position_qty
        is_closing = held * signed < 0
        with localcontext(prec=EXACT_PRECISION):
            position = held + signed
            closed = min(quantity, abs(held)) if is_closing else _ZERO
            gain = (price - self.average_cost) * closed * (1 if held > 0 else -1)
            if position == 0:
                average_cost = _ZERO
            elif not is_closing:
                average_cost = (abs(held) * self.average_cost + quantity * price) / abs(position)
            elif quantity > abs(held):
                average_cost = price
            else:
                average_cost = self.average_cost
        day, realized = self._realized_with(gain, trading_day_of(filled_at))
        return replace(
            self.with_opened(side, -quantity),
            position_qty=position,
            average_cost=average_cost,
            realized_pnl_today=realized,
            trading_day=day,
            last_fill_price=price,
        )

    def after_venue_reset(self) -> "Exposure":
        """Without a position, as when the Account was opened with a Venue grant.

        Open Orders end one by one. What was realized today stays, because a Venue reset neither
        starts a new Trading day nor lifts the Daily loss limit.
        """
        return replace(self, position_qty=_ZERO, average_cost=_ZERO)

    def _realized_with(self, gain: Decimal, day: date) -> tuple[date, Decimal]:
        if self.trading_day is None or day > self.trading_day:
            return day, gain
        if day < self.trading_day:  # Reported late: it belongs to a day that is over.
            return self.trading_day, self.realized_pnl_today
        return day, self.realized_pnl_today + gain

    def pnl(self, today: date, mid: Decimal | None) -> Decimal:
        """P&L realized on the Trading day `today`, plus unrealized P&L at `mid`."""
        with localcontext(prec=EXACT_PRECISION):
            return self.realized_pnl(today) + self.unrealized_pnl(mid)

    def realized_pnl(self, today: date) -> Decimal:
        # A Venue's clock may be slightly ahead, so its fills can already carry the next day.
        if self.trading_day is not None and self.trading_day >= today:
            return self.realized_pnl_today
        return _ZERO

    def unrealized_pnl(self, mid: Decimal | None) -> Decimal:
        price = self.valuation_price(mid)
        if self.position_qty == 0 or price is None:
            return _ZERO
        with localcontext(prec=EXACT_PRECISION):
            return (price - self.average_cost) * self.position_qty

    def valuation_price(self, mid: Decimal | None) -> Decimal | None:
        """The Mid, or the Account's last fill price while there is none."""
        return self.last_fill_price if mid is None else mid

    @property
    def is_unused(self) -> bool:
        """Whether every Order in the symbol was rejected, which leaves a row all the same."""
        return self.last_fill_price is None and not self.open_buy_qty and not self.open_sell_qty


_COLUMNS = """symbol, position_qty, open_buy_qty, open_sell_qty, average_cost, realized_pnl_today,
    trading_day, last_fill_price"""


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
            updated_at = now()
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
            account_id,
            exposure.symbol.value,
        ),
    )
