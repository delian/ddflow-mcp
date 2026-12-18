"""B11eebee1a7: provider rows are readable figures, and rework names say what they count."""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from metrics_fixture import frozen, twelve

from ddflow.services import metrics as M


def summary_text() -> str:
    log = twelve()
    st, cfg, now = frozen(log)
    return M.run(log.events, st, cfg, now, view="summary").text


def provider_rows(text: str) -> dict[str, str]:
    rows = {}
    for line in text.splitlines():
        if line.lstrip().startswith(("[runs]", "[swarm]")):
            metric = re.search(r"(runs|swarm)\.[a-z_]+", line)
            assert metric, line
            rows[metric.group(0)] = line
    return rows


def test_provider_rows_round_values_and_carry_definitions():
    """A raw provider value must not leak more than two decimal places into the summary."""
    rows = provider_rows(summary_text())
    assert {
        "runs.first_pass_rate",
        "runs.runs_per_merge",
        "swarm.merged_per_hour",
        "swarm.review_rework_rate",
        "swarm.rework_rate",
        "swarm.agent_hours_per_item",
    } <= rows.keys()

    for metric, line in rows.items():
        # No trailing word boundary: duration values end in s, m or h and must not be invisible.
        decimals = re.findall(r"(?<![\w.])\d+\.(\d+)", line)
        assert all(len(digits) <= 2 for digits in decimals), (metric, line)
        assert " — " in line, (metric, "missing one-line definition", line)

    assert "%" in rows["runs.first_pass_rate"]
    assert "0.15" in rows["swarm.merged_per_hour"]
    assert re.search(r"\d+(?:\.\d+)?[smh]\b", rows["swarm.agent_hours_per_item"])


def test_the_two_rework_figures_name_their_different_populations():
    """Later-bug-only rework and gate-return-plus-bug rework cannot share a bare label."""
    text = summary_text()
    late_bug = next(line for line in text.splitlines() if "completed items hit" in line)
    gate_rework = [line for metric, line in provider_rows(text).items() if "rework_rate" in metric]

    late_name = late_bug.split(":", 1)[0]
    assert "bug" in late_name and "rework" in late_name
    assert late_bug.count("completed items") == 1
    assert gate_rework
    for line in gate_rework:
        gate_name = line.split(":", 1)[0]
        assert "gate" in gate_name and "rework" in gate_name
        assert gate_name != late_name
        assert "merged items" in line
        assert "returned from any gate" in line
        assert "later bug" in line
