"""Which files are made from the results."""

from pathlib import Path

from meridian.benchmarks._charts import charts
from meridian.benchmarks._documents import fill
from meridian.benchmarks._facts import facts
from meridian.benchmarks._results import load_results

RESULTS = Path("docs/benchmarks/results.json")
DOCUMENTS = (Path("README.md"), Path("docs/benchmarks.md"), Path("docs/design.md"))


def render(root: Path) -> dict[Path, str]:
    """Return the content of every generated file, by its path in the repository."""
    results = load_results(root / RESULTS)
    known = facts(results)
    return {
        **{path: fill((root / path).read_text(encoding="utf-8"), known) for path in DOCUMENTS},
        **{RESULTS.parent / name: svg for name, svg in charts(results).items()},
    }
