"""A run at the testnet compared with a Tape on which the two Queue models fill at other times."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import polars as pl
import pytest
from market_tape import BTC, ask, bid, gap, snapshot, trade, update, write_market_tape

from meridian.bot import FillMessage, OrderMessage
from meridian.engine import QueueModel
from meridian.marketdata import MarketRecord, Side
from meridian.realism import (
    Comparison,
    LiveRun,
    NothingToCompareError,
    Position,
    compare_run,
    live_run,
    render_report,
    write_report,
)

SECOND = 10**9
ROUND = 10
"""Seconds from one Order's arrival to the next."""
PROPORTIONAL_FILL, PESSIMISTIC_FILL = 2, 6
"""Seconds from an Order's arrival to its fill under each model."""
START = 100

type Record = tuple[int, MarketRecord]
type History = list[OrderMessage | FillMessage]


def round_of_market(start: int) -> list[Record]:
    """A best bid of 5 that a buy at 99 waits behind, whose cancels only one model believes."""
    return [
        (start * SECOND, update(bid("99", "5"))),
        ((start + 1) * SECOND, update(bid("99", "3"))),
        ((start + PROPORTIONAL_FILL) * SECOND, trade(Side.SELL, "99", "4")),
        ((start + PESSIMISTIC_FILL) * SECOND, trade(Side.SELL, "99", "3")),
        ((start + 7) * SECOND, update(bid("99", "4"))),
    ]


def market(tmp_path: Path, rounds: int, *more: Record) -> Path:
    records = [
        (0, snapshot(bid("99", "5"), ask("101", "5"))),
        *(each for i in range(rounds) for each in round_of_market(START + i * ROUND)),
        *more,
        ((START + rounds * ROUND) * SECOND, update(bid("90", "1"))),
    ]
    return write_market_tape(tmp_path / "tape", sorted(records, key=lambda each: each[0]))


def moment(seconds: float) -> str:
    return (datetime.fromtimestamp(0, UTC) + timedelta(seconds=seconds)).isoformat()


def live_order(
    number: int,
    arrives: float,
    *fills: tuple[float, str, str],
    end: tuple[float, str, str | None] | None = None,
    taken: bool = True,
    **changes: Any,
) -> History:
    """What the gateway tells of an Order sent and answered 50 ms around its arrival.

    A fill is its time, price and quantity, and an end is its time, status and reason.
    """
    order_id = str(UUID(int=number))
    order = {
        "id": order_id,
        "symbol": BTC,
        "side": "BUY",
        "time_in_force": "GTC",
        "price": "99",
        "quantity": "1",
        "filled_quantity": "0",
        "status": "PENDING_SEND",
        "reason": None,
        "created_at": moment(arrives - 0.05),
        "updated_at": moment(arrives - 0.05),
        **changes,
    }

    def changed(at: float, status: str, reason: str | None = None) -> OrderMessage:
        now = order | {"status": status, "reason": reason, "updated_at": moment(at)}
        return OrderMessage.model_validate({"cursor": "1", "order": now})

    messages: History = [changed(arrives - 0.05, "PENDING_SEND")]
    if taken:
        messages.append(changed(arrives + 0.05, "ACCEPTED"))
    for at, price, quantity in fills:
        fill = {
            "venue_fill_id": f"{number}-{at}",
            "order_id": order_id,
            "symbol": BTC,
            "side": order["side"],
            "price": price,
            "quantity": quantity,
            "fee": "0",
            "fee_asset": "USDT",
            "filled_at": moment(at),
        }
        messages.append(FillMessage.model_validate({"cursor": "1", "fill": fill}))
    if end is not None:
        messages.append(changed(*end))
    return messages


def run_of(*histories: History, known_until: float = 10_000) -> LiveRun:
    history = [message for history in histories for message in history]
    return live_run(history, int(known_until * SECOND))


def rounds_filled_after(waits: Sequence[float]) -> LiveRun:
    """One Order per round, which the testnet fills this long after its arrival."""
    arrivals = [START + i * ROUND + 0.5 for i in range(len(waits))]
    return run_of(
        *(
            live_order(i, at, (at + wait, "99", "1"))
            for i, (at, wait) in enumerate(zip(arrivals, waits, strict=True))
        )
    )


SOON, LATE = PROPORTIONAL_FILL - 0.5, PESSIMISTIC_FILL - 0.5


@pytest.mark.parametrize(
    ("wait", "closer"), [(SOON, QueueModel.PROPORTIONAL), (LATE, QueueModel.PESSIMISTIC)]
)
def test_the_model_that_fills_when_the_testnet_does_wins(
    wait: float, closer: QueueModel, tmp_path: Path
) -> None:
    comparison = compare_run(rounds_filled_after([wait] * 12), market(tmp_path, 12))

    verdict = comparison.verdict
    assert verdict is not None
    assert verdict.closer is closer
    assert verdict.mismatch[closer] == 0
    assert verdict.stretches_won[closer] == 10
    assert verdict.testnet_position is Position.BETWEEN
    assert f"The {closer.name.lower()} Queue model tracks the testnet better" in render_report(
        comparison
    )


def test_a_run_that_favors_both_models_gives_no_answer(tmp_path: Path) -> None:
    comparison = compare_run(rounds_filled_after([SOON, LATE] * 6), market(tmp_path, 12))

    assert comparison.verdict is not None
    assert comparison.verdict.closer is None
    assert "does not tell the two Queue models apart" in render_report(comparison)


def test_too_few_orders_give_no_answer(tmp_path: Path) -> None:
    comparison = compare_run(rounds_filled_after([SOON] * 9), market(tmp_path, 9))

    assert comparison.verdict is not None
    assert comparison.verdict.closer is None
    assert "fewer than 10 Orders" in render_report(comparison)


def test_a_testnet_outside_both_models_is_said_to_be_another_market(tmp_path: Path) -> None:
    comparison = compare_run(rounds_filled_after([0.5] * 12), market(tmp_path, 12))

    assert comparison.verdict is not None
    assert comparison.verdict.closer is QueueModel.PROPORTIONAL
    assert comparison.verdict.testnet_position is Position.SOONER
    assert "Neither model describes the testnet" in render_report(comparison)


def compare_one(tmp_path: Path, history: History, *more: Record) -> Comparison:
    return compare_run(run_of(history), market(tmp_path, 1, *more))


def test_fill_ratio_price_and_timing_are_measured_per_model(tmp_path: Path) -> None:
    half = live_order(1, START + 0.5, (START + 4, "99", "0.5"))

    [compared] = compare_one(tmp_path, half).orders

    proportional = compared.simulated[QueueModel.PROPORTIONAL]
    pessimistic = compared.simulated[QueueModel.PESSIMISTIC]
    assert compared.filled_share(compared.testnet) == 0.5
    assert compared.filled_after_ns(compared.testnet) is None
    assert compared.filled_after_ns(proportional) == 1.5 * SECOND
    assert compared.filled_after_ns(pessimistic) == 5.5 * SECOND
    assert compared.price_advantage(QueueModel.PROPORTIONAL) == 0
    # Compared for 9.5 s: all apart from 2 s to 4 s, and half apart from then on.
    assert compared.mismatch(QueueModel.PROPORTIONAL) == pytest.approx((2 + 6 / 2) / 9.5)
    assert compared.mismatch(QueueModel.PESSIMISTIC) == pytest.approx((2 / 2 + 4 / 2) / 9.5)


@pytest.mark.parametrize(
    ("side", "limit", "testnet_price", "advantage"),
    [("BUY", "110", "102", 1 / 102), ("SELL", "90", "100", -1 / 100)],
)
def test_a_better_simulated_price_is_positive_for_either_side(
    side: str, limit: str, testnet_price: str, advantage: float, tmp_path: Path
) -> None:
    at = START + 0.5
    crossing = live_order(1, at, (at + 0.01, testnet_price, "1"), side=side, price=limit)

    [compared] = compare_one(tmp_path, crossing).orders

    assert compared.price_advantage(QueueModel.PESSIMISTIC) == pytest.approx(advantage)
    assert not compared.rested


def test_an_order_filled_on_arrival_in_one_market_does_not_judge_the_models(tmp_path: Path) -> None:
    at_testnet = live_order(1, START + 0.5, (START + 0.51, "98", "1"))
    in_simulator = live_order(2, START + 0.6, (START + 5, "101", "1"), price="101")
    never_rests = live_order(
        3, START + 0.7, end=(START + 0.75, "EXPIRED", None), time_in_force="IOC"
    )

    comparison = compare_run(run_of(at_testnet, in_simulator, never_rests), market(tmp_path, 1))

    assert len(comparison.orders) == 3
    assert comparison.rested == ()
    assert comparison.verdict is None
    assert "no Order rested in both markets" in render_report(comparison)


def test_simulated_fills_after_the_testnet_canceled_do_not_count(tmp_path: Path) -> None:
    canceled = live_order(1, START + 0.5, end=(START + 4, "CANCELED", None))

    [compared] = compare_one(tmp_path, canceled).orders

    assert compared.end_ns == (START + 4) * SECOND
    assert compared.simulated[QueueModel.PROPORTIONAL].fills
    assert not compared.simulated[QueueModel.PESSIMISTIC].fills


def test_fills_from_after_the_tape_or_the_history_ends_do_not_count(tmp_path: Path) -> None:
    late = live_order(1, START + 0.5, (START + 50, "99", "1"))
    tape = market(tmp_path, 1)

    [until_the_tape_ends] = compare_run(run_of(late), tape).orders
    [until_it_was_read] = compare_run(run_of(late, known_until=START + 3), tape).orders

    assert not until_the_tape_ends.testnet.fills
    assert until_the_tape_ends.simulated[QueueModel.PESSIMISTIC].fills
    assert not until_it_was_read.simulated[QueueModel.PESSIMISTIC].fills


def test_orders_that_did_not_reach_both_markets_are_counted_and_left_out(tmp_path: Path) -> None:
    before_the_tape_has_a_new_book = START - 5
    comparison = compare_run(
        run_of(
            live_order(1, START + 0.5),
            live_order(2, START + 0.5, taken=False, end=(START + 1, "REJECTED", "no funds")),
            live_order(3, before_the_tape_has_a_new_book),
            live_order(4, START + 500),
        ),
        market(tmp_path, 1),
    )

    assert [each.order.id.int for each in comparison.orders] == [1]
    assert comparison.not_taken == 1
    assert comparison.refused == 1
    assert comparison.after_the_end == 1


def test_only_orders_from_the_asked_time_are_taken() -> None:
    history = [each for i in range(4) for each in live_order(i, START + i)]

    run = live_run(
        history, 0, start_ns=(START + 1) * SECOND - SECOND // 2, until_ns=(START + 2) * SECOND
    )

    assert [order.id.int for order in run.orders] == [1, 2]


def test_gaps_and_venue_resets_are_warned_about(tmp_path: Path) -> None:
    wiped = live_order(1, START + 0.5, end=(START + 4, "CANCELED", "venue reset"))

    report = render_report(compare_one(tmp_path, wiped, ((START + 8) * SECOND, gap())))

    assert "the Tape has 1 Gap in this time" in report
    assert "a Venue reset ended 1 Order" in report


def test_the_report_says_that_the_two_markets_differ(tmp_path: Path) -> None:
    report = render_report(compare_one(tmp_path, live_order(1, START + 0.5)))

    assert "The testnet is not the market on the Tape" in report
    assert "nothing here separates the two" in report


def test_the_same_run_gives_the_same_files(tmp_path: Path) -> None:
    tape = market(tmp_path, 12)
    run = rounds_filled_after([SOON] * 12)

    for name in ("one", "two"):
        write_report(compare_run(run, tape), tmp_path / name)

    for file in ("report.md", "orders.parquet"):
        assert (tmp_path / "one" / file).read_bytes() == (tmp_path / "two" / file).read_bytes()
    orders = pl.read_parquet(tmp_path / "one" / "orders.parquet")
    assert orders.height == 12
    assert orders["proportional_mismatch"].to_list() == [0.0] * 12
    assert orders["pessimistic_filled"].to_list() == orders["testnet_filled"].to_list()


def test_a_run_without_a_comparable_order_is_an_error(tmp_path: Path) -> None:
    tape = market(tmp_path, 1)

    with pytest.raises(NothingToCompareError, match="took no Order"):
        compare_run(run_of(), tape)
    with pytest.raises(NothingToCompareError, match="no current book"):
        compare_run(run_of(live_order(1, START - 5)), tape)
