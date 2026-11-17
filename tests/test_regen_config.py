"""``[regen]``: how a conflict or staleness in a regenerable (pinned) file is classed.

Config only (RG-classes-config): the knobs exist, are documented, are safe by default
(report, no automatic action) and are bounded. Their readers are the RG-* items named in
``tests/test_ratchet_no_dead_knobs.py``.
"""

from __future__ import annotations

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from ddflow.config import KNOB_DOCS, Config
from ddflow.config_sections._docs import DECLARED

KEYS = (
    "regen.conflict_class",
    "regen.recipe_classes",
    "regen.stale_status",
    "regen.main_red_exempt",
    "regen.auto_commit",
    "regen.data_only",
    "regen.max_regens_per_day",
    "regen.max_regens_per_sha",
    "regen.max_diff_lines",
)


def test_knob_exists_and_defaults_safe():
    rg = Config().regen
    assert rg.conflict_class == "report"
    assert rg.recipe_classes == []
    assert rg.stale_status == "warn"
    assert rg.main_red_exempt is False
    assert rg.auto_commit == "off"
    assert rg.data_only == "additions"
    assert rg.max_regens_per_day > 0
    assert rg.max_regens_per_sha > 0
    assert rg.max_diff_lines > 0


@pytest.mark.parametrize("key", KEYS)
def test_every_knob_is_documented(key):
    assert key in KNOB_DOCS and len(KNOB_DOCS[key]) > 40


def test_explain_lists_the_class_knob():
    rows = {k: v for k, v, *_ in Config.load().explain()}
    assert "regen.conflict_class" in rows


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("regen.conflict_class", "ours"),
        ("regen.stale_status", "ignore"),
        ("regen.auto_commit", "always"),
        ("regen.data_only", "anything"),
        ("regen.max_regens_per_day", 0),
        ("regen.max_regens_per_sha", True),
        ("regen.max_diff_lines", -1),
        ("regen.recipe_classes", ["golden-snapshots"]),
        ("regen.recipe_classes", ["golden-snapshots=ours"]),
        ("regen.recipe_classes", "golden-snapshots=report"),
    ],
)
def test_bad_values_are_refused(key, bad):
    meta = DECLARED[key]
    refused = (meta.choices and bad not in meta.choices) or (meta.check and meta.check(bad))
    assert refused, f"{key} accepted {bad!r}"


@pytest.mark.parametrize(
    ("key", "good"),
    [
        ("regen.conflict_class", "regenerate"),
        ("regen.recipe_classes", ["golden-snapshots=regenerate", "readme-knobs=block"]),
        ("regen.recipe_classes", []),
    ],
)
def test_good_values_are_accepted(key, good):
    meta = DECLARED[key]
    assert (not meta.choices or good in meta.choices) and not (meta.check and meta.check(good))


def test_the_safe_choice_is_the_strictest_fallback():
    assert DECLARED["regen.conflict_class"].strictest[0] == "report"
    assert DECLARED["regen.auto_commit"].strictest[0] == "off"
    assert DECLARED["regen.data_only"].strictest[0] == "additions"
