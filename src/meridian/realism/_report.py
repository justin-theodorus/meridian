"""Writes a comparison as a Markdown report and one Parquet row per Order."""

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from statistics import fmean, median
from typing import Any

import polars as pl

from meridian.backtest.results import DECIMAL, TIMESTAMP
from meridian.engine import QueueModel
from meridian.realism._comparison import (
    MIN_STRETCH_NS,
    QUEUE_MODELS,
    STRETCHES,
    STRETCHES_TO_WIN,
    ComparedOrder,
    Comparison,
    Outcome,
    Pace,
    Verdict,
)

REPORT_FILE = "report.md"
ORDERS_FILE = "orders.parquet"
_NS_PER_SECOND = 10**9
_BASIS_POINTS = 10_000
_UNITS_PER_ONE = 10**8

type Market = Callable[[ComparedOrder], Outcome]
"""Finds an Order's outcome in one market."""

_FAIRNESS = """\
## What this comparison can and cannot say

The testnet is not the market on the Tape. It has its own book and its own trades, made by other
traders, while the Tape records Binance's public feed. An Order therefore waits behind other
liquidity in the two markets, and other trades reach it. The differences in this report add up that
difference between the markets and any error of the Simulator, and nothing here separates the two.
They are not the error of the Simulator against the real Binance.

What makes the comparison as fair as it can be:

- **The same Orders.** The Orders the Bot sent are replayed as they were, each when it reached the
  testnet. The strategy does not run again, because it would react to its simulated fills and send
  other Orders.
- **The same time.** Fills count until the Order ended at the testnet or the comparison ended,
  whichever came first, in both markets.
- **One difference between the replays.** Both use the same Tape and the same arrivals, so only
  the Queue model tells their fills apart.
- **Only Orders that rested in both markets judge the Queue models.** One that filled on arrival in
  either says nothing about its queue. Both markets say of each fill whether the Order was the
  maker, which had rested, or the taker, which filled on arrival. For testnet fills that do not say,
  on arrival means before the testnet's answer came, or at another price than the Order's limit,
  which a resting Order never gets.
- **The same hour for each Order.** The mismatch looks at the hour after an Order's arrival, so that
  an Order sent early in the run weighs as much as one sent late. Orders from the last hour of the
  comparison are not used for the answer.

What stays unfair:

- The Queue model that comes closer may do so because the testnet's queues are shorter or longer
  than the real ones. If the testnet's fills lie outside those of both models, the markets differ by
  more than the models do, and the answer says little about queues.
- An Order is part of the testnet's book, where others can react to it. The Simulator's market never
  reacts.
- When an Order reached the testnet is an estimate: halfway between its submit and the answer. The
  Tape's times are those of the recorder's clock, and a testnet fill's is Binance's.
- Testnet fills that do not say maker or taker can be misjudged; the table of the run counts those
  that do. An Order that rested for less time than the testnet's answer took is then left out. If
  Binance's clock is ahead of the gateway's, one that filled on arrival at exactly its limit can
  look as if it had rested, and then it judges the Queue models too.
- An Order that was canceled counts as open until the gateway learned of it.
- An Order that was canceled at the testnet stays open in the Simulator. Its own later fills are
  left out, but it can still take trades from the Bot's other Orders.
- Where two of the Bot's own Orders meet, the Simulator matches them, while the testnet may end one
  of them instead.
- The stretches that judge the Queue models are not independent, because an Order can stay open
  through several of them. Fees are not compared.
"""


def write_report(comparison: Comparison, directory: Path) -> None:
    """Raises FileExistsError rather than replace an earlier report."""
    directory.mkdir(parents=True)
    orders_frame(comparison).write_parquet(directory / ORDERS_FILE)
    # Last, so a directory with a report is complete.
    (directory / REPORT_FILE).write_text(render_report(comparison), encoding="utf-8")


def render_report(comparison: Comparison) -> str:
    judged = comparison.judged
    sections = [
        "# Simulator realism report",
        _answer(comparison.verdict),
        *_warnings(comparison),
        "## The run",
        _run_table(comparison),
        "## All compared Orders",
        _results_table(comparison.orders),
        "## Orders that judge the Queue models",
        _results_table(judged) if judged else "None.",
        _how_to_read(),
        _FAIRNESS.rstrip(),
    ]
    return "\n\n".join(sections) + "\n"


def _answer(verdict: Verdict | None) -> str:
    if verdict is None:
        return (
            "**This run cannot say which Queue model tracks the testnet better**, because no Order "
            "rested in both markets with a whole hour of the comparison after its arrival."
        )
    if not verdict.stretches_won:
        return (
            "**This run cannot say which Queue model tracks the testnet better**, because the "
            "Orders that judge them span less than "
            f"{STRETCHES * MIN_STRETCH_NS / _NS_PER_SECOND / 60:.0f} minutes."
        )
    won = " and ".join(
        f"the {_name(model)} model in {count}" for model, count in verdict.stretches_won.items()
    )
    evidence = (
        f"Of {STRETCHES} equally long stretches of the run, {won} came closer; "
        f"{STRETCHES_TO_WIN} are needed. On average the testnet filled Orders that rested "
        f"{verdict.testnet_pace.value}. It is another market than the one on the Tape, so read "
        "the last section before using this answer."
    )
    closer = verdict.closer
    if closer is None:
        return f"**This run does not tell the two Queue models apart.** {evidence}"
    answer = f"**The {_name(closer)} Queue model tracks the testnet better.** {evidence}"
    if verdict.testnet_pace is Pace.BETWEEN:
        return answer
    return (
        f"{answer} Neither model describes the testnet here, and the {_name(closer)} one is only "
        "the less wrong of the two."
    )


def _warnings(comparison: Comparison) -> list[str]:
    warnings = []
    if comparison.gaps:
        warnings.append(
            f"**Warning:** the Tape has {_count(comparison.gaps, 'Gap')} in this time. Trades lost "
            "with them make simulated fills late or missing. Compare a time without Gaps instead."
        )
    if comparison.wiped:
        warnings.append(
            f"**Warning:** a Venue reset ended {_count(comparison.wiped, 'Order')}. It is noticed "
            "a minute or more after it happened, so these Orders were compared for too long. "
            "Compare the time before it instead."
        )
    return warnings


def _run_table(comparison: Comparison) -> str:
    start_ns = min(each.order.arrival_ns for each in comparison.orders)
    waits_ns = [each.order.answered_ns - each.order.arrival_ns for each in comparison.orders]
    symbols = sorted({each.order.submit.symbol for each in comparison.orders})
    rows = [
        ("Symbols", ", ".join(symbols)),
        ("First arrival", _time(start_ns)),
        ("End of the comparison", _time(comparison.end_ns)),
        ("Orders compared", str(len(comparison.orders))),
        ("Orders that rested in both markets", str(len(comparison.rested))),
        ("Of these, with the whole hour after their arrival compared", str(len(comparison.judged))),
        ("Testnet fills that say maker or taker", _flagged(comparison)),
        ("Filled on arrival at the testnet", _on_arrival(comparison, _testnet)),
        *(
            (
                f"Filled on arrival in the Simulator, {_name(model)}",
                _on_arrival(comparison, _simulated(model)),
            )
            for model in QUEUE_MODELS
        ),
        ("Left out: not taken by the testnet", str(comparison.not_taken)),
        ("Left out: the testnet's answer was lost or late", str(comparison.unknown_arrival)),
        ("Left out: the Tape had no current book", str(comparison.refused)),
        ("Left out: after the end of the comparison", str(comparison.after_the_end)),
        ("Median time from arrival to the testnet's answer", _seconds(median(waits_ns))),
        ("Gaps on the Tape", str(comparison.gaps)),
        ("Tape hash", comparison.replays[QueueModel.PROPORTIONAL].tape_hash),
        *(
            (f"Output hash, {_name(model)}", replay.output_hash)
            for model, replay in comparison.replays.items()
        ),
    ]
    return _table(["", ""], rows)


def _flagged(comparison: Comparison) -> str:
    fills = [fill for each in comparison.orders for fill in each.testnet.fills]
    return f"{sum(fill.is_maker is not None for fill in fills)} of {len(fills)}"


def _on_arrival(comparison: Comparison, market: Market) -> str:
    return str(sum(market(each).filled_on_arrival for each in comparison.orders))


def _results_table(orders: Sequence[ComparedOrder]) -> str:
    header = ["", "Testnet", *(_name(model).capitalize() for model in QUEUE_MODELS)]
    return _table(header, [*_market_rows(orders), *_difference_rows(orders)])


def _market_rows(orders: Sequence[ComparedOrder]) -> list[tuple[str, ...]]:
    def each_market(name: str, value: Callable[[Market], str]) -> tuple[str, ...]:
        return name, value(_testnet), *(value(_simulated(model)) for model in QUEUE_MODELS)

    return [
        each_market(
            "Fill ratio",
            lambda market: _percent(fmean(each.filled_share(market(each)) for each in orders)),
        ),
        each_market(
            "Orders filled in full",
            lambda market: str(
                sum(each.filled_after_ns(market(each)) is not None for each in orders)
            ),
        ),
        each_market(
            "Orders without a fill",
            lambda market: str(sum(not market(each).fills for each in orders)),
        ),
        each_market(
            "Median time to fill in full",
            lambda market: _seconds(_median(each.filled_after_ns(market(each)) for each in orders)),
        ),
    ]


def _difference_rows(orders: Sequence[ComparedOrder]) -> list[tuple[str, ...]]:
    def each_model(name: str, value: Callable[[QueueModel], str]) -> tuple[str, ...]:
        """The testnet's own column stays empty."""
        return name, "", *(value(model) for model in QUEUE_MODELS)

    return [
        each_model(
            "Fill ratio minus the testnet's",
            lambda model: _points(
                fmean(
                    each.filled_share(each.simulated[model]) - each.filled_share(each.testnet)
                    for each in orders
                )
            ),
        ),
        each_model(
            "Orders with a fill in both markets",
            lambda model: str(len(_advantages(orders, model))),
        ),
        each_model(
            "Fill price against the testnet's, mean",
            lambda model: _basis_points(_mean(_advantages(orders, model))),
        ),
        each_model(
            "Fill price against the testnet's, mean size of the difference",
            lambda model: _basis_points(
                _mean([abs(each) for each in _advantages(orders, model)]), signed=False
            ),
        ),
        each_model(
            "Orders filled in full in both markets",
            lambda model: str(len(_delays_ns(orders, model))),
        ),
        each_model(
            "Filled later than at the testnet, median",
            lambda model: _seconds(_median(_delays_ns(orders, model)), signed=True),
        ),
        each_model(
            "Filled later or sooner, median size of the difference",
            lambda model: _seconds(_median(abs(each) for each in _delays_ns(orders, model))),
        ),
        each_model(
            "Mismatch",
            lambda model: f"{fmean(each.mismatch(model) for each in orders):.4f}",
        ),
    ]


def _how_to_read() -> str:
    return """\
Every Order counts the same, whatever its size.

- **Fill ratio** is the filled share of an Order, averaged over the Orders.
- **Fill price** compares the average price of an Order's fills. Above zero, the Simulator's was
  better for the trader. A resting Order fills at its limit price, so only Orders that filled on
  arrival can differ.
- **Times** count from an Order's arrival to its last fill, and only for Orders that filled in full.
  They leave out the Orders one market never filled, which the mismatch includes.
- **Mismatch** is the difference between the filled shares in the two markets, averaged over the
  hour after an Order's arrival: 0 for the same fills at the same times, 1 for an Order that one
  market filled at once and the other never. It covers fill ratio and timing in one number, so the
  Queue models are judged by it."""


def orders_frame(comparison: Comparison) -> pl.DataFrame:
    """One row per compared Order, for looking into what the report adds up."""
    markets = ["testnet", *(_name(model) for model in QUEUE_MODELS)]
    schema: dict[str, Any] = {
        "order_id": pl.String(),
        "symbol": pl.String(),
        "side": pl.String(),
        "price": DECIMAL,
        "quantity": DECIMAL,
        "arrived": TIMESTAMP,
        "compared_until": TIMESTAMP,
        "rested": pl.Boolean(),
    }
    for market in markets:
        schema |= {
            f"{market}_filled": DECIMAL,
            f"{market}_average_price": pl.Float64(),
            f"{market}_on_arrival": pl.Boolean(),
            f"{market}_last_fill": TIMESTAMP,
        }
    schema |= {f"{_name(model)}_mismatch": pl.Float64() for model in QUEUE_MODELS}
    return pl.DataFrame(
        [_order_row(each) for each in comparison.orders], schema=schema, orient="row"
    )


def _order_row(compared: ComparedOrder) -> tuple[object, ...]:
    order = compared.order
    outcomes = [compared.testnet, *(compared.simulated[model] for model in QUEUE_MODELS)]
    return (
        str(order.id),
        order.submit.symbol,
        order.submit.side.name,
        None if order.submit.price is None else _decimal(order.submit.price),
        _decimal(order.submit.quantity),
        order.arrival_ns,
        compared.end_ns,
        compared.rested,
        *(value for outcome in outcomes for value in _outcome_values(outcome)),
        *(compared.mismatch(model) for model in QUEUE_MODELS),
    )


def _outcome_values(outcome: Outcome) -> tuple[object, ...]:
    price = outcome.average_price
    return (
        _decimal(outcome.filled_quantity),
        None if price is None else price / _UNITS_PER_ONE,
        outcome.filled_on_arrival,
        outcome.fills[-1].at_ns if outcome.fills else None,
    )


def _testnet(compared: ComparedOrder) -> Outcome:
    return compared.testnet


def _simulated(model: QueueModel) -> Market:
    return lambda each: each.simulated[model]


def _advantages(orders: Sequence[ComparedOrder], model: QueueModel) -> list[float]:
    found = (each.price_advantage(model) for each in orders)
    return [each for each in found if each is not None]


def _delays_ns(orders: Sequence[ComparedOrder], model: QueueModel) -> list[int]:
    times = [
        (each.filled_after_ns(each.simulated[model]), each.filled_after_ns(each.testnet))
        for each in orders
    ]
    return [one - other for one, other in times if one is not None and other is not None]


def _mean(values: Sequence[float]) -> float | None:
    return fmean(values) if values else None


def _median(values: Any) -> float | None:
    known = [value for value in values if value is not None]
    return median(known) if known else None


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    lines = [header, ["---"] * len(header), *rows]
    return "\n".join(f"| {' | '.join(cells)} |" for cells in lines)


def _name(model: QueueModel) -> str:
    return model.name.lower()


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _percent(share: float) -> str:
    return f"{share:.1%}"


def _points(share: float) -> str:
    return f"{share * 100:+.1f} points"


def _basis_points(share: float | None, *, signed: bool = True) -> str:
    if share is None:
        return "n/a"
    return f"{share * _BASIS_POINTS:{'+' if signed else ''}.2f} bps"


def _seconds(duration_ns: float | None, *, signed: bool = False) -> str:
    if duration_ns is None:
        return "n/a"
    return f"{duration_ns / _NS_PER_SECOND:{'+' if signed else ''}.3f} s"


def _time(timestamp_ns: int) -> str:
    time = datetime.fromtimestamp(timestamp_ns // _NS_PER_SECOND, UTC)
    return f"{time:%Y-%m-%d %H:%M:%S} UTC"


def _decimal(units: int) -> Decimal:
    return Decimal(units) / _UNITS_PER_ONE
