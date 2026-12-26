"""A gate, CI or probe subprocess does not inherit the caller's git identity (B478d776cc1).

A lane is launched with ``GIT_AUTHOR_*`` / ``GIT_COMMITTER_*`` set, so its own commits are
signed (its private HOME hides the git config). Those variables beat every ``git config``, so
a test that commits in its own scratch repository failed in every lane, the baseline probe
inherited them too, and ddflow reported a green main as red.
"""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

import _isolation as ISO
import pytest

from ddflow.config import Config
from ddflow.services import bisect, onboard_tests, pins, repro_facts, reprocheck, smoke
from ddflow.services import gates as G
from ddflow.services.ci.runner_stages import stage_env
from ddflow.services.gateenv import child_env, without_git_identity
from ddflow.services.lane_headless import IDENTITY_ENV

#: Spelled out here, not imported: on unfixed code this file must still collect and FAIL.
IDENTITY = tuple(
    f"GIT_{who}_{what}" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL", "DATE")
)
SHOW = 'printf "[%s]" "$(env | grep -c -E "^GIT_(AUTHOR|COMMITTER)_")"'
PY_SHOW = "import os; print(sorted(k for k in os.environ if k.startswith(('GIT_AUTHOR_', 'GIT_COMMITTER_'))))"


@pytest.fixture(autouse=True)
def lane_identity(monkeypatch):
    for name in IDENTITY:
        monkeypatch.setenv(name, "2026-01-01T00:00:00Z" if name.endswith("DATE") else "lane")


def test_every_variable_the_lane_launcher_sets_is_withheld():
    launched = {name for _, names in IDENTITY_ENV for name in names}
    assert launched <= set(IDENTITY)
    assert not launched & set(child_env())


def test_a_gate_command_does_not_see_the_lanes_git_identity(tmp_path):
    outcome, ev = G.run_command_gate(G.GateDef(id="t", command=SHOW), tmp_path)
    assert outcome == "passed", ev
    assert "[0]" in ev["tail"], ev


def test_the_lane_keeps_its_own_identity():
    child_env()
    assert os.environ["GIT_AUTHOR_NAME"] == "lane"


def test_keep_env_preserves_a_named_identity_variable():
    cfg = Config()
    cfg.gates.keep_env = ["GIT_AUTHOR_NAME"]
    got = child_env(cfg)
    assert got["GIT_AUTHOR_NAME"] == "lane"
    assert "GIT_COMMITTER_NAME" not in got


def test_a_ci_stage_does_not_see_the_lanes_git_identity():
    assert not set(stage_env(Config())) & set(IDENTITY)


def test_a_bisect_probe_does_not_see_the_lanes_git_identity(tmp_path):
    line = f"{shlex.quote(sys.executable)} -c " + shlex.quote(
        "import os, sys; sys.exit(1 if 'GIT_AUTHOR_NAME' in os.environ else 0)"
    )
    assert bisect.command_probe(line + " {tests}", tmp_path)(["x"]) is True


def test_an_onboarding_baseline_does_not_see_the_lanes_git_identity(tmp_path):
    code, out = onboard_tests._run_bounded(SHOW, tmp_path, 60)
    assert code == 0 and "[0]" in out, out


def test_a_bug_repro_line_does_not_see_the_lanes_git_identity(tmp_path):
    out = tmp_path / "out"
    code, tail_bytes, _ = reprocheck._one_run(tmp_path, out, SHOW, 1000, 60)
    assert code == 0 and b"[0]" in tail_bytes, tail_bytes


def test_a_smoke_step_does_not_see_the_lanes_git_identity(tmp_path):
    done, why = smoke._run([sys.executable, "-c", PY_SHOW], tmp_path, smoke._Budget(60, lambda: 0))
    assert not why and done.stdout.strip() == "[]", done.stdout


def test_a_repro_bundle_test_run_does_not_see_the_lanes_git_identity(tmp_path, monkeypatch):
    (tmp_path / "test_seen.py").write_text(
        "import os\n\ndef test_seen():\n    assert 'GIT_AUTHOR_NAME' not in os.environ\n"
    )
    monkeypatch.chdir(tmp_path)
    got = repro_facts.test_run(tmp_path, "test_seen.py", 4000, 120)
    assert got["exit_code"] == 0, got


def test_a_pin_recipe_does_not_see_the_lanes_git_identity(tmp_path):
    argv = (sys.executable, "-c", PY_SHOW)
    recipe = pins.Recipe(name="r", files=("x",), check=argv, regen=argv)
    got = pins._run(tmp_path, argv, recipe, 60, write=False)
    assert got.stdout.strip() == "[]", got.stdout


KEPT = "import os, sys; sys.exit(0 if os.environ.get('GIT_AUTHOR_NAME') == 'lane' and 'GIT_AUTHOR_EMAIL' not in os.environ else 1)"
KEPT_LINE = f"{shlex.quote(sys.executable)} -c {shlex.quote(KEPT)}"


def _bisect(project, elsewhere):
    return bisect.command_probe(KEPT_LINE + " {tests}", project)(["x"]) is True


def _onboarding(project, elsewhere):
    return onboard_tests._run_bounded(KEPT_LINE, elsewhere, 60, project)[0] == 0


def _repro_line(project, elsewhere):
    return reprocheck._one_run(elsewhere, elsewhere / "out", KEPT_LINE, 1000, 60, project)[0] == 0


def _smoke(project, elsewhere):
    budget = smoke._Budget(60, lambda: 0)
    return smoke._run([sys.executable, "-c", KEPT], project, budget)[0].returncode == 0


def _pin(project, elsewhere):
    argv = (sys.executable, "-c", KEPT)
    recipe = pins.Recipe(name="r", files=("x",), check=argv, regen=argv)
    return pins._run(project, argv, recipe, 60, write=False).returncode == 0


def _bundle(project, elsewhere):
    (elsewhere / "test_kept.py").write_text(
        "import os\n\ndef test_kept():\n    assert os.environ['GIT_AUTHOR_NAME'] == 'lane'\n"
        "    assert 'GIT_AUTHOR_EMAIL' not in os.environ\n"
    )
    return repro_facts.test_run(project, "test_kept.py", 4000, 120)["exit_code"] == 0


@pytest.mark.parametrize("probe", [_bisect, _onboarding, _repro_line, _smoke, _pin, _bundle])
def test_every_direct_probe_keeps_what_the_project_keeps(tmp_path, monkeypatch, probe):
    """Bug Ba59d3a0890: a project whose tests commit with the environment's identity names it in
    [gates].keep_env; its gate passed and a bisect of the same tests failed by itself."""
    project, elsewhere = tmp_path / "project", tmp_path / "elsewhere"
    (project / ".ddflow").mkdir(parents=True)
    elsewhere.mkdir()
    (project / ".ddflow" / "config.toml").write_text('[gates]\nkeep_env = ["GIT_AUTHOR_NAME"]\n')
    monkeypatch.chdir(elsewhere)
    assert probe(project, elsewhere)


def test_a_config_that_cannot_be_read_keeps_nothing(tmp_path):
    (tmp_path / ".ddflow").mkdir()
    (tmp_path / ".ddflow" / "config.toml").write_text("[gates\n")
    assert not set(without_git_identity(tmp_path)) & set(IDENTITY)


def test_the_suite_itself_drops_an_inherited_git_identity(tmp_path: Path):
    env = dict.fromkeys(IDENTITY, "lane")
    env[ISO.HOME_ENV] = str(tmp_path)
    ISO.isolate_environment(env)
    assert not set(env) & set(IDENTITY)
