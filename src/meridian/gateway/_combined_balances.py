"""A User's balances over all their Accounts, shown in the Base currency.

For display only: this reads the Ledger, writes nothing, and the Ledger never revalues.
"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from typing import Annotated, cast

from fastapi import APIRouter, Depends, Request

from meridian.gateway._accounts import list_accounts
from meridian.gateway._dependencies import Database, SignedInUser
from meridian.gateway._ledger_reads import Ledger
from meridian.gateway.ecb import BASE_CURRENCY, EcbRates, ReferenceRates
from meridian.ledger import Amount, AssetBalance

ASSUMED_EQUAL = {"USDT": "USD"}
"""Assets shown at 1.00 of a currency, which is an assumption and not a market price."""

_CENT = Decimal("0.01")
_ZERO = Decimal(0)
# A holding has no upper limit, and Decimal's usual 28 digits would refuse or round a long one.
_DIGITS = 100
_RATE_DIGITS = 12

router = APIRouter(prefix="/v1/combined-balances", tags=["ledger"])


@dataclass(frozen=True, slots=True)
class CombinedAsset:
    asset: str
    holding: Amount
    """Over all the User's Accounts."""
    assumed_equal_to: str | None
    """The currency this Asset is assumed to be worth exactly 1.00 of."""
    rate: Amount | None
    """The Base currency per unit, rounded. None if the ECB has no rate for the Asset."""
    value: Amount | None
    """In the Base currency, to the cent. None if something is held but there is no rate."""


@dataclass(frozen=True, slots=True)
class CombinedBalances:
    base_currency: str
    total: Amount | None
    """The sum of the values there are, to the cent. None while there are no rates at all."""
    rate_date: date | None
    """The day the ECB published the rates."""
    are_rates_old: bool
    """Whether the ECB should have published newer rates by now."""
    assets: list[CombinedAsset]
    """Those with a rate first, then by name."""


def _ecb_rates(request: Request) -> EcbRates:
    return cast(EcbRates, request.app.state.ecb_rates)


@router.get("")
async def get_combined_balances(
    caller: SignedInUser,
    database: Database,
    ledger: Ledger,
    ecb_rates: Annotated[EcbRates, Depends(_ecb_rates)],
) -> CombinedBalances:
    """What the User holds over all their Accounts, in SGD at the latest ECB reference rates.

    USDT counts as 1.00 USD, which is an assumption. Assets without a rate, such as coins, are
    listed but are not in the total.
    """
    accounts = await list_accounts(caller, database)
    balances = [balance for account in accounts for balance in await ledger.balances(account.id)]
    rates = await ecb_rates.latest()
    return _combine(balances, rates, ecb_rates.today())


def _combine(
    balances: Iterable[AssetBalance], rates: ReferenceRates | None, today: date
) -> CombinedBalances:
    with localcontext(prec=_DIGITS):
        holdings: defaultdict[str, Decimal] = defaultdict(Decimal)
        for balance in balances:
            holdings[balance.asset] += balance.holding
        values = {asset: _value(asset, holding, rates) for asset, holding in holdings.items()}
        assets = [
            CombinedAsset(
                asset=asset,
                holding=holding,
                assumed_equal_to=ASSUMED_EQUAL.get(asset),
                rate=_rate(asset, rates),
                value=None if (value := values[asset]) is None else value.quantize(_CENT),
            )
            for asset, holding in holdings.items()
        ]
        total = sum((value for value in values.values() if value is not None), _ZERO)
        return CombinedBalances(
            base_currency=BASE_CURRENCY,
            total=None if rates is None else total.quantize(_CENT),
            rate_date=None if rates is None else rates.published_on,
            are_rates_old=rates is not None and rates.is_old(today),
            assets=sorted(assets, key=lambda each: (each.rate is None, each.asset)),
        )


def _value(asset: str, holding: Decimal, rates: ReferenceRates | None) -> Decimal | None:
    if not holding:
        return _ZERO
    per_euro = _per_euro(asset, rates)
    if rates is None or per_euro is None:
        return None
    return holding * rates.per_euro[BASE_CURRENCY] / per_euro


def _rate(asset: str, rates: ReferenceRates | None) -> Decimal | None:
    one = _value(asset, Decimal(1), rates)
    if one is None:
        return None
    with localcontext(prec=_RATE_DIGITS):
        return +one


def _per_euro(asset: str, rates: ReferenceRates | None) -> Decimal | None:
    return None if rates is None else rates.per_euro.get(ASSUMED_EQUAL.get(asset, asset))
