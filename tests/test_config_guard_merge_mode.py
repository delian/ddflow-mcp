"""The config guard orders `merge.when_main_red`: hold, promiscuous, warn, allow.

D-config-guard-answers-2026-11-30 and D-config-guard-operator-loosens-2026-12-01: loosening a
listed check needs the operator (or an approval they answered), tightening is free, and a
direction that cannot be established counts as loosening.
"""

from __future__ import annotations

import itertools

import pytest

from ddflow.services.approvals import config_guard as AG

STRICTEST_FIRST = ("hold", "promiscuous", "warn", "allow")


def _t(mode) -> dict:
    return {} if mode is None else {"merge": {"when_main_red": mode}}


@pytest.mark.parametrize(
    ("before", "after"), list(itertools.combinations(STRICTEST_FIRST, 2)), ids="-".join
)
def test_loosening_needs_the_operator_and_tightening_is_free(before: str, after: str) -> None:
    assert "merge.when_main_red" in AG.problem(_t(before), _t(after))
    assert AG.problem(_t(before), _t(after), operator=True) == ""
    assert AG.problem(_t(after), _t(before)) == ""


@pytest.mark.parametrize(
    ("before", "after"),
    [("warn", None), ("hold", None), (None, "warn"), (None, "promiscuous"), ("bogus", "warn")],
)
def test_an_undeterminable_direction_is_loosening(before, after) -> None:
    assert "merge.when_main_red" in AG.problem(_t(before), _t(after))


def test_setting_the_strictest_mode_is_always_free() -> None:
    for before in (None, "bogus", *STRICTEST_FIRST):
        assert AG.problem(_t(before), _t("hold")) == ""


def test_the_values_in_force_decide_the_direction() -> None:
    file_before, file_after = _t(None), _t("warn")
    effective = (_t("allow"), _t("warn"))
    assert AG.problem(file_before, file_after, effective=effective) == ""
    effective = (_t("promiscuous"), _t("warn"))
    assert "merge.when_main_red" in AG.problem(file_before, file_after, effective=effective)


def test_the_writer_reads_the_merge_section_in_force(repo, monkeypatch) -> None:
    """Through the one config writer: an agent may tighten, not loosen, the effective mode."""
    from conftest import run_cli

    run_cli(repo, "init")
    monkeypatch.setenv("DDFLOW_AGENT", "agent-under-test")
    monkeypatch.setenv("CLAUDECODE", "1")
    code, out, err = run_cli(repo, "config", "merge.when_main_red", "hold", "--local")
    assert code == 0, out + err
    code, out, err = run_cli(repo, "config", "merge.when_main_red", "warn", "--local")
    assert code != 0 and "merge.when_main_red" in out + err
