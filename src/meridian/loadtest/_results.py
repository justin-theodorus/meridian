"""What a load test found, kept as one JSON file per run and as tables over all of them."""

from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path

from pydantic import AwareDatetime, BaseModel

REPORT_FILE = "report.md"
TARGET_P99_MS = 50
_SUSTAINED_SHARE = 0.99
_PUNCTUAL_MS = 5
"""A 99th percentile of late sends up to this cannot explain a missed target."""


class Verdict(StrEnum):
    WITHIN = "within"
    """The rate was sustained with the 99th percentile of order-to-ack below the target."""
    STACK = "stack"
    """The stack did not keep up."""
    GENERATOR = "generator"
    """The generator sent too late, so the step says nothing about the stack."""


class Spread(BaseModel):
    """None is something that never happened, such as the ack of an Order that was refused."""

    p50_ms: float | None
    p90_ms: float | None
    p99_ms: float | None
    max_ms: float | None


class ClockOffset(BaseModel):
    ms: float
    uncertainty_ms: float | None
    """None if no Order was answered."""


class Window(BaseModel):
    from_seconds: int
    acks_per_second: float
    order_to_ack: Spread
    """Of the Orders that were due in it."""


class LimitCheck(BaseModel):
    """The Bot that submitted at twice the rate its Account may."""

    sent: int
    saved: int
    refused: int
    allowed: int
    """The most Orders that the submit limit lets through in the time the gateway took them."""


class IsolationCheck(BaseModel):
    refused: int
    """Requests of one Bot for another's Account, all answered as if it did not exist."""
    own_reads: int
    """Lists of a Bot's own Orders, searched for those of others."""
    unanswered: int


class Step(BaseModel):
    """One rate held for some time. Latencies count from when each Order was due."""

    orders_per_second: float
    seconds: float
    warm_up_seconds: float
    due: int
    """Orders of the measured time. Those of the warm-up are left out of every number but CPU."""
    acks_per_second: float
    order_to_ack: Spread
    order_to_ack_from_send: Spread
    """The same without what the generator sent too late."""
    order_to_answer: Spread
    gateway_p99_at_most_ms: float | None = None
    """By the gateway's own histogram, from the arrival of the submit, warm-up included.
    None if it is beyond the last bucket, or if there were no acks."""
    send_delay: Spread
    """How late the generator sent."""
    order_to_ack_of_acknowledged: Spread | None = None
    """Without the Orders that were refused or never acknowledged. None in results from before the
    gateway refused any, like the two below."""
    refused_per_second: float | None = None
    """What the overloaded gateway answered with 503 and Retry-After. Not among the failures."""
    send_to_refusal: Spread | None = None
    fill_delay: Spread | None = None
    """From each fill's match until the gateway began to save it. None in older results."""
    failures: dict[str, int]
    resent: int
    orders_by_status: dict[str, int]
    clock_offset: ClockOffset
    cpus_used: dict[str, float] = {}
    """By each service and the generator, as a number of CPUs."""
    settled_after_seconds: float | None = None
    """From the last answer until every Order had ended and every fill was booked."""
    windows: list[Window]
    limit: LimitCheck | None = None
    isolation: IsolationCheck | None = None
    problems: list[str] = []
    """Whatever is wrong however fast it was, such as an Order that was lost."""

    @property
    def is_sustained(self) -> bool:
        return self.acks_per_second >= _SUSTAINED_SHARE * self.orders_per_second

    @property
    def verdict(self) -> Verdict:
        if self.is_sustained and _is_fast(self.order_to_ack):
            return Verdict.WITHIN
        is_punctual = (late := self.send_delay.p99_ms) is not None and late <= _PUNCTUAL_MS
        if is_punctual or not _is_fast(self.order_to_ack_from_send):
            return Verdict.STACK
        return Verdict.GENERATOR


def _is_fast(latency: Spread) -> bool:
    return latency.p99_ms is not None and latency.p99_ms < TARGET_P99_MS


class LoadResult(BaseModel):
    target: str
    """The machine and the market, as whoever started the run named them."""
    machine: str
    cpus: int
    started_at: AwareDatetime
    ended_at: AwareDatetime
    bots: int
    is_search: bool
    """Whether the steps look for the knee, or are one sustained run."""
    steps: list[Step]

    @property
    def problems(self) -> list[str]:
        return [
            f"at {step.orders_per_second:g}/s: {problem}"
            for step in self.steps
            for problem in step.problems
        ]

    @property
    def knee(self) -> tuple[float | None, float | None]:
        """The highest rate within the target, and the lowest one at which the stack missed it."""
        return knee_of(self.steps)


def knee_of(steps: Sequence[Step]) -> tuple[float | None, float | None]:
    rates = {step.orders_per_second for step in steps}
    judged = {rate: judge(steps, rate) for rate in rates}
    return (
        max((rate for rate in rates if judged[rate] is Verdict.WITHIN), default=None),
        min((rate for rate in rates if judged[rate] is Verdict.STACK), default=None),
    )


def judge(steps: Sequence[Step], rate: float) -> Verdict | None:
    """What the steps at one rate say together, or None if it takes another one to tell.

    A rate that was sustained but too slow may only have met a disturbance, and one such step would
    send the search far too low. So it takes two of up to three steps to miss the target that way.
    """
    tried = [step for step in steps if step.orders_per_second == rate]
    if any(step.verdict is Verdict.GENERATOR for step in tried):
        return Verdict.GENERATOR
    slow = [step for step in tried if step.verdict is Verdict.STACK]
    if len(slow) >= 2 or not all(step.is_sustained for step in slow):
        return Verdict.STACK
    return Verdict.WITHIN if len(tried) - len(slow) > len(slow) else None


def save_result(result: LoadResult, directory: Path) -> Path:
    """Add the run to the directory, and write the report over every run in it."""
    directory.mkdir(parents=True, exist_ok=True)
    kind = "knee" if result.is_search else "run"
    path = directory / f"{result.started_at:%Y%m%dT%H%M%SZ}-{kind}.json"
    path.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
    runs = [
        LoadResult.model_validate_json(each.read_bytes())
        for each in sorted(directory.glob("*.json"))
    ]
    (directory / REPORT_FILE).write_text(render_report(runs), encoding="utf-8")
    return path


def render_report(runs: Sequence[LoadResult]) -> str:
    return "\n".join(["# Load tests", "", *(_render(run) for run in runs)])


def _render(run: LoadResult) -> str:
    title = "search for the knee" if run.is_search else "sustained run"
    header = (
        *("Orders/s due", "Seconds", "Acks/s", "Order-to-ack p50", "p99", "p99 from send"),
        *("p99 of the acknowledged", "Refused/s", "Send to refusal p99"),
        *("Fills recorded late p50", "p99", "longest"),
        *("Order-to-answer p99", "Sent late p99", "Failed", "Settled after", "Gateway CPUs"),
        "Result",
    )
    rows = [
        (
            f"{step.orders_per_second:g}",
            f"{step.seconds:g}",
            step.acks_per_second,
            _ms(step.order_to_ack.p50_ms),
            _ms(step.order_to_ack.p99_ms),
            _ms(step.order_to_ack_from_send.p99_ms),
            _p99_or_blank(step.order_to_ack_of_acknowledged),
            "" if step.refused_per_second is None else step.refused_per_second,
            _p99_or_blank(step.send_to_refusal) if step.refused_per_second else "",
            *_fill_delay(step.fill_delay),
            _ms(step.order_to_answer.p99_ms),
            _ms(step.send_delay.p99_ms),
            sum(step.failures.values()),
            "never"
            if step.settled_after_seconds is None
            else f"{step.settled_after_seconds:.0f} s",
            step.cpus_used.get("gateway", ""),
            _RESULTS[step.verdict],
        )
        for step in run.steps
    ]
    return "\n".join(
        [
            f"## {run.started_at:%Y-%m-%d %H:%M} UTC, {run.target}: {title}",
            "",
            f"{run.bots} Bots, each with its own Account. {summarize(run)}",
            "",
            *(_row(cells) for cells in (header, ["---"] * len(header), *rows)),
            "",
            *_guards(run),
            *(f"- PROBLEM: {problem}" for problem in run.problems),
            f"- Machine: {run.machine}, {run.cpus} CPUs. The generator ran on it too, so if the "
            "stack did as well, they shared those CPUs.",
            "",
        ]
    )


_RESULTS = {
    Verdict.WITHIN: "within target",
    Verdict.STACK: "stack missed it",
    Verdict.GENERATOR: "generator too slow, no result",
}


def summarize(run: LoadResult) -> str:
    """The answer in one or two sentences."""
    within, missed = run.knee
    if run.is_search:
        if within is None and missed is None:
            return "The generator could not keep up, so there is no knee."
        if within is None:
            return f"p99 order-to-ack was not below {TARGET_P99_MS} ms even at {missed:g} Orders/s."
        if missed is None:
            return (
                f"p99 order-to-ack was below {TARGET_P99_MS} ms up to {within:g} Orders/s; the "
                "knee is beyond that."
            )
        return (
            f"p99 order-to-ack crosses {TARGET_P99_MS} ms between {within:g} and {missed:g} "
            "Orders/s."
        )
    [step] = run.steps
    kept = "was sustained" if step.is_sustained else "was NOT sustained"
    answer = (
        f"{step.orders_per_second:g} Orders/s for {step.seconds:g} s {kept}: "
        f"{step.acks_per_second:g} acks/s, p99 order-to-ack {_ms(step.order_to_ack.p99_ms)}."
    )
    if step.refused_per_second:
        answer += f" {step.refused_per_second:g}/s were refused for overload."
    broke = next((w for w in step.windows if not _is_fast(w.order_to_ack)), None)
    if broke is not None and step.verdict is not Verdict.WITHIN:
        answer += f" p99 first reached {TARGET_P99_MS} ms after {broke.from_seconds} s."
    if step.verdict is Verdict.GENERATOR:
        answer += " The generator sent too late for this to count against the stack."
    return answer


def _guards(run: LoadResult) -> list[str]:
    lines = []
    for step in run.steps:
        if (limit := step.limit) is not None:
            lines.append(
                f"- Submit limit under load: one Account sent {limit.sent} Orders, {limit.saved} "
                f"were taken of at most {limit.allowed} allowed, {limit.refused} got HTTP 429."
            )
        if (isolation := step.isolation) is not None:
            lines.append(
                f"- Isolation under load: {isolation.refused} requests for another Bot's Account "
                f"were refused, {isolation.own_reads} lists of a Bot's own Orders held no other's, "
                f"{isolation.unanswered} probes got no answer."
            )
    return lines


def _p99_or_blank(latency: Spread | None) -> str:
    return "" if latency is None else _ms(latency.p99_ms)


def _fill_delay(late: Spread | None) -> tuple[str, str, str]:
    """In seconds, because under overload it was minutes."""
    if late is None or late.p50_ms is None or late.p99_ms is None or late.max_ms is None:
        return "", "", ""
    p50, p99, longest = (f"{ms / 1000:.2f} s" for ms in (late.p50_ms, late.p99_ms, late.max_ms))
    return p50, p99, longest


def _ms(value: float | None) -> str:
    return "never" if value is None else f"{value:.1f} ms"


def _row(cells: Sequence[object]) -> str:
    return "| " + " | ".join(str(cell).replace("|", "\\|") for cell in cells) + " |"
