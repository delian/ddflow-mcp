"""The slow stages of a full run use several workers (CI-slow-stages-in-parallel).

One worker took 558 s for the seven scenario tests, the longest of which takes 179 s; four took 232
to 270 s, eight 202 s. The compatibility matrix: 49, 17 to 20, and 14 s. Every scenario makes its own
folder and the released versions the matrix builds are behind a lock, so nothing is shared.

GOVERNS: .pre-commit-config.yaml
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest

GOVERNS = (".pre-commit-config.yaml",)
CONFIG = Path(__file__).resolve().parents[1] / ".pre-commit-config.yaml"


def _entry(hook: str) -> list[str]:
    block = CONFIG.read_text("utf-8").partition(f"- id: {hook}\n")[2].partition("- id: ")[0]
    folded = re.search(r"entry:\s*(?:>-\n)?(.*?)\n\s+language:", block, re.S)
    assert folded, hook
    return shlex.split(folded[1])


@pytest.mark.parametrize(
    ("hook", "tests"),
    [("compat-slow", "tests/compat"), ("scenarios-slow", "tests/test_scenarios.py")],
)
def test_a_slow_stage_runs_its_slow_tests_on_a_few_workers(hook, tests):
    words = _entry(hook)
    assert tests in words and words[words.index("-m") + 1] == "slow"
    # a fixed few, not `auto`: seven tests need no worker for each core of a big host
    assert 2 <= int(words[words.index("-n") + 1]) <= 8
