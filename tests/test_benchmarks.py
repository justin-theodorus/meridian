"""The benchmark page, the README and the design doc against the numbers they show."""

import re
from datetime import date
from pathlib import Path

import pytest

from meridian.benchmarks import DOCUMENTS, RESULTS, Results, claims, facts, load_results, render
from meridian.benchmarks._charts import charts
from meridian.benchmarks._documents import fill

ROOT = Path(__file__).parent.parent
LINK = re.compile(r"\]\(([^)\s]+)\)|(?:srcset|src)=\"([^\"]+)\"")
CODE = re.compile(r"```.*?```", re.DOTALL)


@pytest.fixture
def results() -> Results:
    return load_results(ROOT / RESULTS)


def anchors(document: Path) -> set[str]:
    headings = re.findall(r"^#+ (.+)$", CODE.sub("", document.read_text()), re.MULTILINE)
    return {re.sub(r"[^\w\- ]", "", each.lower()).replace(" ", "-") for each in headings}


def test_documents_and_charts_show_the_committed_results() -> None:
    stale = [
        str(path)
        for path, content in render(ROOT).items()
        if not (ROOT / path).exists() or (ROOT / path).read_text() != content
    ]

    assert not stale, "run `python -m meridian.benchmarks`"


@pytest.mark.parametrize("document", DOCUMENTS, ids=str)
def test_every_link_leads_somewhere(document: Path) -> None:
    broken = []
    for markdown, image in LINK.findall((ROOT / document).read_text()):
        target, _, anchor = (markdown or image).partition("#")
        if target.startswith("https://"):
            continue
        path = (ROOT / document).parent / target if target else ROOT / document
        if not path.exists() or (anchor and anchor not in anchors(path)):
            broken.append(markdown or image)

    assert not broken


def test_every_claim_of_the_readme_has_a_number_and_a_harness(results: Results) -> None:
    sections = anchors(ROOT / "docs" / "benchmarks.md")

    for claim in claims(results):
        assert claim.number
        assert claim.section in sections
        assert (ROOT / claim.harness).is_file()


def test_a_result_that_is_missing_is_shown_as_not_measured(results: Results) -> None:
    missing = results.model_copy(
        update={
            "coverage": None,
            "backtest_week": None,
            "chaos": results.chaos.model_copy(update={"kind": None}),
        }
    )

    known = facts(missing)
    assert known["claims"].count("not measured yet") >= 3
    assert "Not measured yet" in known["coverage"]
    assert "Not measured yet" in known["chaos.kind"]
    assert "7 days" in known["claims.pending"]


def test_recovery_times_and_their_chart_wait_for_a_measurement(results: Results) -> None:
    def with_times(seconds: list[float] | None) -> Results:
        target = results.chaos.compose
        runs = [run.model_copy(update={"recovery_seconds": seconds}) for run in target.runs]
        compose = target.model_copy(update={"runs": runs})
        chaos = results.chaos.model_copy(update={"compose": compose})
        return results.model_copy(update={"chaos": chaos})

    missing, measured = with_times(None), with_times([1.0, 4.0])

    assert facts(missing)["chaos.gateway"] == "**not measured yet**"
    assert "recover" in facts(missing)["claims.pending"]
    assert "recovery-light.svg" not in charts(missing)
    assert facts(measured)["chaos.gateway"] == "2.5 s in the median, 4.0 s at most"
    assert "recovery-light.svg" in facts(measured)["chaos.recovery-chart"]
    assert "recovery-light.svg" in charts(measured)


def test_a_result_that_arrives_replaces_the_placeholder(results: Results) -> None:
    week = results.backtest_day.model_copy(
        update={"days": 7, "seconds": 100.0, "is_laptop_quiet": True, "measured_on": date.max}
    )
    kind = results.chaos.compose
    known = facts(
        results.model_copy(
            update={
                "backtest_week": week,
                "chaos": results.chaos.model_copy(update={"kind": kind}),
            }
        )
    )

    assert "7 days of BTCUSDT |" in known["backtests"]
    assert "not measured yet" not in known["backtests"]
    assert "kill-gateway" in known["chaos.kind"]
    assert "Kubernetes" not in known["claims.pending"]


def test_numbers_from_a_busy_laptop_say_so_until_they_are_repeated(results: Results) -> None:
    busy = results.engine.model_copy(update={"is_laptop_quiet": False})
    quiet = results.engine.model_copy(update={"is_laptop_quiet": True})

    assert "busy" in facts(results.model_copy(update={"engine": busy}))["engine"]
    assert "busy" not in facts(results.model_copy(update={"engine": quiet}))["engine"]


def test_filling_replaces_only_what_is_marked() -> None:
    text = "about <!-- rate -->1<!-- /rate --> a second, 1 at a time"

    assert fill(text, {"rate": "2"}) == "about <!-- rate -->2<!-- /rate --> a second, 1 at a time"


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("so <!-- other -->1<!-- /other -->", "no result"),
        ("so <!-- rate -->1", "unpaired"),
        ("<!-- rate -->1<!-- /rate --> a second", "begin a line"),
        ("- <!-- rate -->1<!-- /rate --> a second", "begin a line"),
    ],
)
def test_a_marker_that_would_go_wrong_is_refused(text: str, problem: str) -> None:
    with pytest.raises(ValueError, match=problem):
        fill(text, {"rate": "2"})
