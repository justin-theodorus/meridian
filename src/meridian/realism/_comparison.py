"""Compares a run's fills at the testnet with those of the Simulator, Order by Order."""

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from itertools import pairwise
from statistics import fmean

from meridian.engine import QueueModel, Side, TimeInForce
from meridian.realism._live_run import Fill, LiveOrder, LiveRun
from meridian.realism._replay import Replay, replay_orders

QUEUE_MODELS = (QueueModel.PROPORTIONAL, QueueModel.PESSIMISTIC)
STRETCHES = 10
"""How many equally long parts of the run judge the Queue models one by one."""
MIN_STRETCH_NS = 600 * 10**9
"""In a shorter one, a single move of the market could fill every Order."""
STRETCHES_TO_WIN = 9
"""If the stretches were independent, equally good models would get this far in 2 of 100 runs."""
JUDGED_NS = 3600 * 10**9
"""The time after its arrival in which an Order's fills are judged. It is the same for every Order,
so that one sent early in the run weighs as much as one sent late."""


class NothingToCompareError(ValueError):
    """No Order reached both markets."""


@dataclass(frozen=True, slots=True)
class Outcome:
    """What became of one Order in one market while it was compared."""

    fills: tuple[Fill, ...]
    filled_on_arrival: bool
    """Whether any fill was the taker's, which the Simulator always knows. A testnet fill that does
    not say counts if it came before the testnet's answer, which is as exactly as an arrival is
    known, or at another price than the limit, which a resting Order never gets. The price needs no
    clock, and the testnet's can be ahead of the gateway's. Every fill of an IOC Order counts,
    because it never rests."""

    @property
    def filled_quantity(self) -> int:
        return sum(fill.quantity for fill in self.fills)

    @property
    def average_price(self) -> float | None:
        if not self.fills:
            return None
        return sum(fill.price * fill.quantity for fill in self.fills) / self.filled_quantity


@dataclass(frozen=True, slots=True)
class ComparedOrder:
    order: LiveOrder
    end_ns: int
    """Later fills in either market are left out: the Order ended at the testnet, or the run did."""
    testnet: Outcome
    simulated: Mapping[QueueModel, Outcome]

    @property
    def rested(self) -> bool:
        """Whether it waited in the queue of both markets, which is all a Queue model is about."""
        return self.order.submit.time_in_force is TimeInForce.GTC and not any(
            outcome.filled_on_arrival for outcome in (self.testnet, *self.simulated.values())
        )

    def filled_share(self, outcome: Outcome) -> float:
        return outcome.filled_quantity / self.order.submit.quantity

    def filled_after_ns(self, outcome: Outcome) -> int | None:
        """How long the Order took to fill in full, or None if it did not."""
        if outcome.filled_quantity < self.order.submit.quantity:
            return None
        return outcome.fills[-1].at_ns - self.order.arrival_ns

    def average_share(self, outcome: Outcome) -> float:
        """The filled share averaged over the hour after the Order arrived, so sooner is more."""
        return self._over_time(outcome.fills, ())

    def mismatch(self, model: QueueModel) -> float:
        """How far the filled share was from the testnet's, averaged over the same hour.

        0 is the same fills at the same times. 1 is an Order that one market filled at once and the
        other never.
        """
        return self._over_time(self.testnet.fills, self.simulated[model].fills)

    def price_advantage(self, model: QueueModel) -> float | None:
        """By what share of the testnet's price the Simulator's was better for the trader."""
        real, simulated = self.testnet.average_price, self.simulated[model].average_price
        if real is None or simulated is None:
            return None
        gain = real - simulated if self.order.submit.side is Side.BUY else simulated - real
        return gain / real

    def _over_time(self, some: Sequence[Fill], others: Sequence[Fill]) -> float:
        """The average distance between two filled shares."""
        steps = sorted(
            [(fill.at_ns, fill.quantity) for fill in some]
            + [(fill.at_ns, -fill.quantity) for fill in others]
        )
        end_ns = min(self.end_ns, self.order.arrival_ns + JUDGED_NS)
        distance = area = 0
        for (at_ns, quantity), (next_ns, _) in pairwise([*steps, (end_ns, 0)]):
            distance += quantity
            area += abs(distance) * max(0, min(next_ns, end_ns) - at_ns)
        return area / JUDGED_NS / self.order.submit.quantity


class Pace(Enum):
    """Where the testnet's fills lie between those of the two Queue models."""

    BETWEEN = "between when the two models did"
    SOONER = "sooner than either model did"
    LATER = "later than either model did"


@dataclass(frozen=True, slots=True)
class Verdict:
    """Which Queue model's fills were closer to the testnet's, by `Comparison.judged`."""

    mismatch: Mapping[QueueModel, float]
    stretches_won: Mapping[QueueModel, int]
    """Empty when the run is too short to be cut into stretches."""
    testnet_pace: Pace

    @property
    def closer(self) -> QueueModel | None:
        """None if the run does not tell them apart."""
        for model, won in self.stretches_won.items():
            if won >= STRETCHES_TO_WIN and self.mismatch[model] == min(self.mismatch.values()):
                return model
        return None


@dataclass(frozen=True, slots=True)
class Comparison:
    orders: tuple[ComparedOrder, ...]
    replays: Mapping[QueueModel, Replay]
    not_taken: int
    """Orders that the testnet did not take."""
    unknown_arrival: int
    """Orders whose answer from the testnet was lost or late."""
    refused: int
    """Orders that the Simulator refused, because the Tape had no current book for them."""
    after_the_end: int
    """Orders from after the last Tape record."""
    end_ns: int

    @property
    def rested(self) -> tuple[ComparedOrder, ...]:
        return tuple(each for each in self.orders if each.rested)

    @property
    def judged(self) -> tuple[ComparedOrder, ...]:
        """The Orders that judge the Queue models.

        They rested in both markets, and the comparison covers the whole hour after their arrival.
        Fills after it ended are unknown, so a later Order would look better under both models.
        """
        return tuple(
            each for each in self.rested if each.order.arrival_ns + JUDGED_NS <= self.end_ns
        )

    @property
    def wiped(self) -> int:
        """Orders that a Venue reset ended."""
        return sum(
            each.order.is_wiped and each.end_ns == each.order.ended_ns for each in self.orders
        )

    @property
    def gaps(self) -> int:
        return self.replays[QueueModel.PROPORTIONAL].gaps

    @property
    def verdict(self) -> Verdict | None:
        """None without an Order to judge by."""
        judged = self.judged
        if not judged:
            return None
        testnet = fmean(each.average_share(each.testnet) for each in judged)
        simulated = [
            fmean(each.average_share(each.simulated[model]) for each in judged)
            for model in QUEUE_MODELS
        ]
        pace = Pace.BETWEEN
        if testnet > max(simulated):
            pace = Pace.SOONER
        elif testnet < min(simulated):
            pace = Pace.LATER
        return Verdict(_mismatches(judged), _stretches_won(judged), pace)


def compare_run(
    run: LiveRun, tape: str | os.PathLike[str], *, until_ns: int | None = None
) -> Comparison:
    """Replay the run's Orders under each Queue model and compare every fill.

    Raises `NothingToCompareError` if no Order reached both markets, and what a Backtest raises
    for the Tape.
    """
    if not run.orders:
        raise NothingToCompareError("the testnet took no Order in this time")
    # Whether the Simulator takes an Order depends on the Tape alone, so any replay will do.
    replay = replay_orders(tape, run.orders, QueueModel.PROPORTIONAL, until_ns=until_ns)
    # A recorder may still be adding to the Tape, and both models must see the same records.
    until_offset = replay.last_tape_offset + 1
    replays = {
        QueueModel.PROPORTIONAL: replay,
        QueueModel.PESSIMISTIC: replay_orders(
            tape, run.orders, QueueModel.PESSIMISTIC, until_offset=until_offset
        ),
    }
    end_ns = min(run.known_until_ns, replay.last_record_ns)
    compared = tuple(
        _compared(order, replays, end_ns)
        for order in run.orders
        if order.id in replay.fills and order.arrival_ns < end_ns
    )
    if not compared:
        raise NothingToCompareError("the Tape has no current book for any of the Orders")
    return Comparison(
        orders=compared,
        replays=replays,
        not_taken=run.not_taken,
        unknown_arrival=run.unknown_arrival,
        refused=len(replay.refused),
        after_the_end=len(run.orders) - len(compared) - len(replay.refused),
        end_ns=end_ns,
    )


def _compared(
    order: LiveOrder, replays: Mapping[QueueModel, Replay], run_end_ns: int
) -> ComparedOrder:
    end_ns = run_end_ns if order.ended_ns is None else min(order.ended_ns, run_end_ns)

    def outcome(fills: Sequence[Fill]) -> Outcome:
        counted = tuple(each for each in fills if each.at_ns <= end_ns)
        return Outcome(counted, any(_is_on_arrival(order, each) for each in counted))

    return ComparedOrder(
        order=order,
        end_ns=end_ns,
        testnet=outcome(order.fills),
        simulated={model: outcome(replay.fills[order.id]) for model, replay in replays.items()},
    )


def _is_on_arrival(order: LiveOrder, fill: Fill) -> bool:
    if order.submit.time_in_force is TimeInForce.IOC:
        return True
    if fill.is_maker is not None:
        return not fill.is_maker
    return fill.at_ns <= order.answered_ns or fill.price != order.submit.price


def _mismatches(orders: Sequence[ComparedOrder]) -> dict[QueueModel, float]:
    return {model: fmean(each.mismatch(model) for each in orders) for model in QUEUE_MODELS}


def _stretches_won(orders: Sequence[ComparedOrder]) -> dict[QueueModel, int]:
    """In how many stretches each model had the smaller mismatch. A tie or no Order is no win."""
    first_ns, last_ns = orders[0].order.arrival_ns, orders[-1].order.arrival_ns
    if last_ns - first_ns < STRETCHES * MIN_STRETCH_NS:
        return {}
    stretches: list[list[ComparedOrder]] = [[] for _ in range(STRETCHES)]
    for each in orders:
        index = (each.order.arrival_ns - first_ns) * STRETCHES // (last_ns - first_ns)
        stretches[min(index, STRETCHES - 1)].append(each)
    mismatches = [_mismatches(stretch) for stretch in stretches if stretch]
    return {
        model: sum(
            all(each[model] < each[m] for m in each if m is not model) for each in mismatches
        )
        for model in QUEUE_MODELS
    }
