"""The runbooks and the SLO document against what they describe."""

import re
from pathlib import Path

import pytest

from meridian.chaos._scenarios import SCENARIOS

ROOT = Path(__file__).parent.parent
RUNBOOKS = ROOT / "docs" / "runbooks"
# Faults that no scenario causes.
OTHER_RUNBOOKS = {"overload"}
OBJECTIVE = re.compile(
    r"record: meridian:slo_objective:ratio\s+labels: \{ slo: ([a-z-]+),.*\s+expr: vector\((.+)\)"
)
DOCUMENTED = re.compile(r"^\| `([a-z-]+)` \| ([\d.]+)% \|", re.MULTILINE)


@pytest.mark.parametrize("fault", [*SCENARIOS, *OTHER_RUNBOOKS])
def test_every_chaos_scenario_and_other_fault_has_a_runbook(fault: str) -> None:
    text = (RUNBOOKS / f"{fault}.md").read_text()

    headings = re.findall(r"^## (.+)$", text, re.MULTILINE)
    assert [each for each in headings if each in ("Detection", "Impact", "Recovery")] == [
        "Detection",
        "Impact",
        "Recovery",
    ]


def test_every_runbook_is_in_the_index_and_belongs_to_a_known_fault() -> None:
    linked = re.findall(r"\]\(([a-z-]+)\.md\)", (RUNBOOKS / "README.md").read_text())
    faults = set(SCENARIOS) | OTHER_RUNBOOKS

    assert {path.stem for path in RUNBOOKS.glob("*.md")} - {"README"} == faults
    assert set(linked) == faults


def test_the_documented_objectives_are_those_prometheus_uses() -> None:
    rules = (ROOT / "deploy" / "prometheus" / "rules.yml").read_text()
    objectives = {name: round(float(share) * 100, 6) for name, share in OBJECTIVE.findall(rules)}

    documented = DOCUMENTED.findall((ROOT / "docs" / "slos.md").read_text())
    assert objectives
    assert {name: float(percent) for name, percent in documented} == objectives
