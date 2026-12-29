"""The charts as SVG files, one per theme, because GitHub picks an image by the reader's theme."""

import math
import statistics
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from html import escape

from meridian.benchmarks._results import Results

WIDTH = 760
_FONT = "system-ui, -apple-system, 'Segoe UI', sans-serif"
_LEFT, _RIGHT = 24, 24
_BAR = 18


@dataclass(frozen=True, slots=True)
class Theme:
    surface: str
    ink: str
    quiet_ink: str
    grid: str
    series: tuple[str, str, str]


THEMES = {
    "light": Theme("#ffffff", "#191919", "#666666", "#e7e7e7", ("#257de0", "#f47230", "#00b894")),
    "dark": Theme("#0d1117", "#efefef", "#9c9c9c", "#303030", ("#338ced", "#e76624", "#00a888")),
}


def charts(results: Results) -> dict[str, str]:
    """Return each chart by its file name."""
    drawings: dict[str, Callable[[Results, Theme], str]] = {
        "engine-throughput": _engine_throughput,
        "load-latency": _load_latency,
        "realism": _realism,
    }
    if results.chaos.compose.has_recoveries:
        drawings["recovery"] = _recovery
    return {
        f"{name}-{mode}.svg": draw(results, theme)
        for name, draw in drawings.items()
        for mode, theme in THEMES.items()
    }


def _engine_throughput(results: Results, theme: Theme) -> str:
    speed = results.engine.records_per_second
    rows = [
        ("Engine alone, in memory", speed.one_thread),
        ("Behind the lock-free ring", speed.ring),
        ("Behind the queue with a lock", speed.mutex),
        ("Engine alone, reading from disk", speed.one_thread_from_tape),
    ]
    condition = "quiet laptop" if results.engine.is_laptop_quiet else "busy laptop, to be repeated"
    left, top, pitch = 230, 84, 34
    bottom = top + pitch * len(rows)
    scale = _Scale(max(value for _, value in rows) / 1e6, left, WIDTH - 60)
    body = [_vertical_grid(scale, top, bottom, theme)]
    for index, (label, value) in enumerate(rows):
        y = top + pitch * index + pitch / 2
        body += [
            _text(left - 10, y + 4, label, theme.ink, anchor="end"),
            _bar(left, scale(value / 1e6), y, theme.series[0]),
            _text(scale(value / 1e6) + 8, y + 4, f"{value / 1e6:.2f}", theme.ink),
        ]
    return _svg(
        "Engine throughput",
        f"Million market records a second, higher is better ({condition})",
        bottom + 36,
        body,
        theme,
    )


def _load_latency(results: Results, theme: Theme) -> str:
    test = results.load_test
    steps = [step for step in (test.steady, *test.search) if step.p99_ms is not None]
    left, top, bottom = 62, 108, 348
    across = _Scale(max(step.orders_per_second for step in steps), left, WIDTH - 60)
    up = _Scale(max(step.p99_ms or 0 for step in steps), bottom, top)
    goal = up(test.goal_p99_ms)
    body = [_horizontal_grid(up, left, WIDTH - _RIGHT, theme)]
    body += [
        _text(across(tick), bottom + 20, f"{tick:g}", theme.quiet_ink, anchor="middle")
        for tick in across.ticks
    ]
    body += [
        _text((left + WIDTH) / 2, bottom + 42, "Orders a second", theme.quiet_ink, anchor="middle"),
        f'<line x1="{left}" x2="{WIDTH - _RIGHT}" y1="{goal:.1f}" y2="{goal:.1f}" '
        f'stroke="{theme.quiet_ink}" stroke-width="1.5" stroke-dasharray="6 4"/>',
        _text(left + 6, goal - 7, f"goal for p99: {test.goal_p99_ms:g} ms", theme.quiet_ink),
    ]
    for step in steps:
        x = across(step.orders_per_second)
        body += [
            _dot(x, up(value), color, theme)
            for value, color in ((step.p50_ms, theme.series[0]), (step.p99_ms, theme.series[1]))
            if value is not None
        ]
    worst = max(steps, key=lambda step: step.p99_ms or 0)
    body.append(
        _text(
            across(worst.orders_per_second) - 12,
            up(worst.p99_ms or 0) + 18,
            f"{worst.p99_ms:.0f} ms",
            theme.ink,
            anchor="end",
        )
    )
    legend = _legend([("half of the Orders (p50)", 0), ("99 of 100 Orders (p99)", 1)], theme)
    return _svg(
        "Time until an Order is confirmed",
        f"Milliseconds, one pair of dots per try. No dot at "
        f"{test.overload.orders_per_second:g} Orders a second: the gateway collapsed there",
        bottom + 58,
        [legend, *body],
        theme,
    )


def _recovery(results: Results, theme: Theme) -> str:
    target = results.chaos.compose
    scenarios = list(dict.fromkeys(run.scenario for run in target.runs))
    timed = {name: target.recoveries(name) for name in scenarios}
    left, top, pitch = 150, 84, 32
    bottom = top + pitch * len(scenarios)
    longest = max(max(seconds) for seconds in timed.values() if seconds)
    scale = _Scale(longest, left, WIDTH - 130)
    body = [_vertical_grid(scale, top, bottom, theme)]
    for index, (name, seconds) in enumerate(timed.items()):
        y = top + pitch * index + pitch / 2
        body.append(_text(left - 14, y + 4, name, theme.ink, anchor="end"))
        if not seconds:
            body.append(_text(left + 8, y + 4, "not measured yet", theme.quiet_ink))
            continue
        body += [_dot(scale(each), y, theme.series[0], theme) for each in seconds]
        median = f"median {statistics.median(seconds):.1f} s"
        body.append(_text(scale(max(seconds)) + 12, y + 4, median, theme.ink))
    return _svg(
        "Time to recover from a fault",
        "Seconds until a new Order was filled and booked, one dot per fault",
        bottom + 36,
        body,
        theme,
    )


def _realism(results: Results, theme: Theme) -> str:
    left, top, pitch, gap = 200, 108, 22, 22
    scale = _Scale(max(night.fill_seconds_testnet for night in results.realism), left, WIDTH - 70)
    height = 3 * pitch + gap
    bottom = top + height * len(results.realism) - gap
    body = [_vertical_grid(scale, top - 6, bottom + 4, theme)]
    for index, night in enumerate(results.realism):
        start = top + height * index
        middle = start + 1.5 * pitch + 4
        body.append(_text(left - 14, middle, night.night, theme.ink, anchor="end"))
        for row, value in enumerate(
            (
                night.fill_seconds_testnet,
                night.fill_seconds_proportional,
                night.fill_seconds_pessimistic,
            )
        ):
            y = start + pitch * row + pitch / 2
            body += [
                _bar(left, scale(value), y, theme.series[row]),
                _text(scale(value) + 8, y + 4, f"{value:.1f}", theme.ink),
            ]
    legend = _legend(
        [("Binance testnet", 0), ("Simulator, proportional", 1), ("Simulator, pessimistic", 2)],
        theme,
    )
    return _svg(
        "How long a waiting Order took to fill",
        "Median seconds until filled in full, for the same Orders in both markets",
        bottom + 40,
        [legend, *body],
        theme,
    )


class _Scale:
    """A linear axis from 0 to a round number at or above the largest value."""

    def __init__(self, largest: float, start: float, end: float) -> None:
        magnitude = 10.0 ** math.floor(math.log10(largest))
        step = next(
            each
            for each in (magnitude / 5, magnitude / 2, magnitude, 2 * magnitude)
            if largest / each <= 6
        )
        count = math.ceil(largest / step)
        self.ticks = [step * index for index in range(count + 1)]
        self._start = start
        self._per_unit = (end - start) / self.ticks[-1]

    def __call__(self, value: float) -> float:
        return self._start + value * self._per_unit


def _vertical_grid(scale: _Scale, top: float, bottom: float, theme: Theme) -> str:
    return "\n".join(
        f'<line x1="{scale(tick):.1f}" x2="{scale(tick):.1f}" y1="{top}" y2="{bottom}" '
        f'stroke="{theme.grid}"/>\n'
        + _text(scale(tick), bottom + 20, f"{tick:g}", theme.quiet_ink, anchor="middle")
        for tick in scale.ticks
    )


def _horizontal_grid(scale: _Scale, left: float, right: float, theme: Theme) -> str:
    return "\n".join(
        f'<line x1="{left}" x2="{right}" y1="{scale(tick):.1f}" y2="{scale(tick):.1f}" '
        f'stroke="{theme.grid}"/>\n'
        + _text(left - 10, scale(tick) + 4, f"{tick:g}", theme.quiet_ink, anchor="end")
        for tick in scale.ticks
    )


def _bar(start: float, end: float, y: float, color: str) -> str:
    """Square at the axis and rounded at the value."""
    top, bottom, corner = y - _BAR / 2, y + _BAR / 2, 4
    return (
        f'<path d="M{start:.1f} {top:.1f}H{end - corner:.1f}Q{end:.1f} {top:.1f} {end:.1f} '
        f"{top + corner:.1f}V{bottom - corner:.1f}Q{end:.1f} {bottom:.1f} {end - corner:.1f} "
        f'{bottom:.1f}H{start:.1f}Z" fill="{color}"/>'
    )


def _dot(x: float, y: float, color: str, theme: Theme) -> str:
    return (
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="{color}" '
        f'stroke="{theme.surface}" stroke-width="2"/>'
    )


def _legend(entries: list[tuple[str, int]], theme: Theme) -> str:
    parts = []
    x = _LEFT + 5.0
    for label, series in entries:
        parts += [_dot(x, 78, theme.series[series], theme), _text(x + 12, 82, label, theme.ink)]
        x += 200
    return "\n".join(parts)


def _text(
    x: float, y: float, text: str, color: str, *, anchor: str = "start", size: int = 13
) -> str:
    return (
        f'<text x="{x:.1f}" y="{y:.1f}" fill="{color}" font-size="{size}" '
        f'text-anchor="{anchor}">{escape(text)}</text>'
    )


def _svg(title: str, subtitle: str, height: float, body: Iterable[str], theme: Theme) -> str:
    heading = (
        f'<text x="{_LEFT}" y="30" fill="{theme.ink}" font-size="17" font-weight="600">'
        f"{escape(title)}</text>"
    )
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {height:g}" '
        f'width="{WIDTH}" height="{height:g}" role="img" font-family="{_FONT}">',
        f"<title>{escape(title)}</title>",
        f"<desc>{escape(subtitle)}</desc>",
        f'<rect width="100%" height="100%" fill="{theme.surface}"/>',
        heading,
        _text(_LEFT, 52, subtitle, theme.quiet_ink),
        *body,
        "</svg>",
    ]
    return "\n".join(lines) + "\n"
