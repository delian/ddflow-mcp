"""FL-codex-lane-quiet-start: a Codex lane starts with everything that phones out switched off.

A lane's private `config.toml` is the descriptor's `[mcp].config_settings` (data: a project's
`.ddflow/harnesses.d/codex.toml` replaces it). The keys are the ones the offline run of 2026-12-24
passed as `-c` flags (research Rc483b28128); codex 0.172.0 accepted them from config.toml in the
offline run of 2026-12-25. Only the FAKE codex runs here: no real agent.
"""

# ruff: noqa: F811  (pytest fixtures imported from a sibling test)
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_codex_lane_launch import confined, cx, launch, real_home, seen, stop  # noqa: F401
from test_lane_launch_generic import tree  # noqa: F401  (fixtures)

from ddflow.adapters import toml as TOML
from ddflow.services import harnessreg as HR
from ddflow.services.lanes import home_config as HC
from ddflow.services.lanes import launch as LN

#: dotted key -> the typed value codex must read
QUIET = {
    "check_for_update_on_startup": False,
    "analytics.enabled": False,
    "feedback.enabled": False,
    "otel.exporter": "none",
    "features.plugins": False,
    "features.apps": False,
    "features.remote_plugin": False,
    "web_search": "disabled",
    "history.persistence": "none",
}


def _at(doc: dict, dotted: str):
    for part in dotted.split("."):
        assert part in doc, f"the lane's config.toml does not set {dotted}"
        doc = doc[part]
    return doc


def _assert_quiet(config: dict) -> None:
    for key, want in QUIET.items():
        got = _at(config, key)
        assert got == want and type(got) is type(want), f"{key} = {got!r}, not {want!r}"


@pytest.mark.parametrize("entry", [None, {"command": "ddflow"}], ids=["edit-only", "with-server"])
def test_the_codex_home_config_is_quiet_with_and_without_ddflows_server(entry):
    mcp = HR.get("codex").mcp
    text = HC.render("toml", HC.document(mcp, entry))
    _assert_quiet(TOML.DEFAULT.loads(text))


def test_a_sandboxed_lane_is_started_with_the_quiet_config(tmp_path, tree, real_home):
    repo, _wt, home = tree
    r = launch(tmp_path, tree, cx(full_access=False))
    assert isinstance(r, LN.Launched), r
    _assert_quiet(TOML.DEFAULT.loads(seen(tmp_path, r)["config"]))
    stop(r, repo, home)


@confined
def test_a_confined_lane_is_started_with_the_quiet_config(tmp_path, tree, real_home):
    repo, _wt, home = tree
    r = launch(tmp_path, tree)
    assert isinstance(r, LN.Launched), r
    path = Path(seen(tmp_path, r)["codex_home"]) / "config.toml"
    _assert_quiet(TOML.DEFAULT.loads(path.read_text()))
    stop(r, repo, home)
