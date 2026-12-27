"""The ECB's reference rates: what is read, and when the ECB is asked again."""

import asyncio
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from meridian.gateway.ecb import EcbRates, ReferenceRates

from .fake_ecb import RATES, FakeEcb, daily_rates, fake_ecb_server

START = datetime(2026, 12, 24, 16, tzinfo=UTC)
NEXT_DAY = daily_rates({**RATES, "SGD": "1.4"}, "2026-12-28")


@pytest.fixture
def ecb() -> Iterator[FakeEcb]:
    with fake_ecb_server() as server:
        yield server


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


def test_the_rates_of_the_used_currencies_are_read_with_their_date(ecb: FakeEcb) -> None:
    async def read() -> ReferenceRates | None:
        async with EcbRates(ecb.url) as rates:
            return await rates.latest()

    assert asyncio.run(read()) == ReferenceRates(
        date(2026, 12, 24),
        {"USD": Decimal("1.0695"), "IDR": Decimal("19709.66"), "SGD": Decimal("1.3894")},
    )


def test_new_rates_are_picked_up_within_the_hour_and_not_asked_for_sooner(ecb: FakeEcb) -> None:
    async def follow() -> None:
        clock = Clock()
        async with EcbRates(ecb.url, clock) as rates:
            first = await asyncio.gather(*(rates.latest() for _ in range(5)))
            assert ecb.requests == 1
            ecb.body = NEXT_DAY
            clock.now += timedelta(minutes=59)
            assert await rates.latest() == first[0]
            assert ecb.requests == 1
            clock.now += timedelta(minutes=1)
            latest = await rates.latest()
            assert latest is not None
            assert latest.published_on == date(2026, 12, 28)

    asyncio.run(follow())


def test_the_last_rates_stay_while_the_ecb_fails_and_it_is_asked_again(ecb: FakeEcb) -> None:
    async def follow() -> None:
        clock = Clock()
        async with EcbRates(ecb.url, clock) as rates:
            first = await rates.latest()
            assert first is not None
            ecb.status = 503
            clock.now += timedelta(hours=1)
            assert await rates.latest() == first
            assert await rates.latest() == first
            assert ecb.requests == 2
            ecb.status, ecb.body = 200, NEXT_DAY
            clock.now += timedelta(minutes=1)
            latest = await rates.latest()
            assert latest is not None
            assert latest.published_on == date(2026, 12, 28)

    asyncio.run(follow())


@pytest.mark.parametrize(
    "body",
    [
        "",
        "<html>Down for maintenance</html>",
        daily_rates(rate_date="yesterday"),
        daily_rates({"USD": "1.0695"}),
        daily_rates({**RATES, "SGD": "0"}),
        daily_rates({**RATES, "SGD": "NaN"}),
        daily_rates() + " " * 70_000,
        daily_rates().replace("UTF-8", "bogus"),
    ],
    ids=["empty", "html", "date", "no SGD", "zero", "not a number", "too long", "encoding"],
)
def test_an_unusable_answer_gives_no_rates(body: str, ecb: FakeEcb) -> None:
    ecb.body = body

    async def read() -> ReferenceRates | None:
        async with EcbRates(ecb.url) as rates:
            return await rates.latest()

    assert asyncio.run(read()) is None


@pytest.mark.parametrize(("days", "is_old"), [(0, False), (5, False), (6, True)])
def test_rates_are_old_after_the_longest_normal_break(days: int, is_old: bool) -> None:
    rates = ReferenceRates(date(2027, 3, 25), {})

    assert rates.is_old(date(2027, 3, 25) + timedelta(days=days)) is is_old
