"""How numbers are written, the same way in every table and sentence."""

from meridian.benchmarks._results import ChaosTarget, LaptopRun

NOT_MEASURED = "**not measured yet**"


def chaos_totals(target: ChaosTarget) -> str:
    runs = target.runs
    return (
        f"{sum(run.duplicate_fills for run in runs)} duplicates and "
        f"{sum(run.differences for run in runs)} differences over "
        f"{sum(run.orders for run in runs):,} Orders, {sum(run.fills for run in runs):,} fills "
        f"and {sum(run.faults for run in runs)} faults"
    )


def laptop(is_quiet: bool) -> str:
    return "quiet" if is_quiet else "**busy** with other work"


def busy(run: LaptopRun) -> str:
    return "" if run.is_laptop_quiet else " (busy laptop)"


def millions(records_per_second: float) -> str:
    return f"{records_per_second / 1e6:.2f} million"


def ms(milliseconds: float | None) -> str:
    return "never" if milliseconds is None else f"{milliseconds:.1f} ms"
