"""Realized P&L against Average cost, in the Quote asset and without fees.

Unlike balances, both depend on the order of the fills. That is the order they are booked in, which
the bus keeps the same as the gateway's for each Account.
"""

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, localcontext

COST_STEP = Decimal("1e-18")
# Enough digits to keep every product of stored amounts exact, so only the division rounds.
PRECISION = 200


@dataclass(frozen=True, slots=True)
class Holding:
    """A position and what it cost. Both are negative after selling more than was bought.

    The cost is kept instead of the Average cost, which is a quotient and would add a rounding
    error to every fill.
    """

    quantity: Decimal
    cost: Decimal


def trade(before: Holding, bought: Decimal, price: Decimal) -> tuple[Holding, Decimal]:
    """The holding after buying (or, when negative, selling) a quantity, and the realized P&L."""
    with localcontext(prec=PRECISION, rounding=ROUND_HALF_EVEN):
        is_adding = before.quantity * bought >= 0
        closed = (
            Decimal(0) if is_adding else min(abs(bought), abs(before.quantity)).copy_sign(bought)
        )
        after = before.quantity + bought
        if closed == -before.quantity:
            cost_of_closed = before.cost
        else:
            cost_of_closed = (before.cost * -closed / before.quantity).quantize(COST_STEP)
        realized_pnl = -closed * price - cost_of_closed
        cost = before.cost - cost_of_closed + (bought - closed) * price
        return Holding(after, cost), realized_pnl
