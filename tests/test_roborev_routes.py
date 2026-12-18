"""A review gate is not cleared by a roborev route no configuration names (B7165b5870f).

A lane's configured roborev model was its author's own, so `gate record` refused it; the lane
then ran `roborev review --agent opencode --model opencode/<a hosted free model>` and recorded
the gate passed: the diff went to a route nobody configured. roborev is faked: no code is sent
anywhere.
"""

# ruff: noqa: F811 -- `fake_roborev` is a fixture taken from the reviewer-agent tests

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pytest
from conftest import run_cli
from test_standards_roborev_agent import _item, _job, fake_roborev  # noqa: F401

from ddflow.core.model import fold
from ddflow.infra.log import EventLog

CONFIGURED = "lanhost/vendor/Kimi-X"
HOSTED = "opencode/deepseek-flash-free"


@pytest.fixture
def store(tmp_path, monkeypatch):
    """roborev's own (global) store, empty unless a test writes its config."""
    path = tmp_path / "store"
    path.mkdir()  # after fake_roborev's: a test asking for both gets this empty one
    monkeypatch.setenv("ROBOREV_DATA_DIR", str(path))
    return path


def _configured(repo: Path) -> str:
    head = _item(repo)
    (repo / ".roborev.toml").write_text(f"agent = 'kilo'\nmodel = '{CONFIGURED}'\n")
    return head


def _record(repo: Path, head: str, outcome: str = "passed", *extra: str):
    args = ["gate", "record", "T1", "standards", "--outcome", outcome, "--evidence", "roborev"]
    if head:
        args += ["--reviewed-sha", head]
    if outcome != "passed":
        args += ["--reason", "why"]
    return run_cli(repo, *args, *extra, agent="impl")


def _outcome(repo: Path) -> str:
    gate = fold(EventLog(repo).read_all(), strict=False).items["T1"].gates.get("standards")
    return gate.outcome if gate else ""


def _override(id_: int, head: str, agent: str, model: str) -> dict:
    return {**_job(id_, head, agent, model), "requested_model": model}


@pytest.mark.parametrize(
    ("agent", "model"),
    [("opencode", HOSTED), ("kilo", HOSTED), ("opencode", CONFIGURED), ("opencode", "")],
)
@pytest.mark.parametrize("outcome", ["passed", "partial"])
def test_an_unconfigured_route_clears_nothing(repo, fake_roborev, store, agent, model, outcome):
    head = _configured(repo)
    fake_roborev([_override(7, head, agent, model)])
    code, out, err = _record(repo, head, outcome)
    assert code == 3, out + err
    assert _outcome(repo) == ""
    said = out + err
    assert "unavailable" in said and "no configuration names" in said, said


@pytest.mark.parametrize("outcome", ["unavailable", "failed"])
def test_what_does_not_clear_the_gate_is_still_recorded(repo, fake_roborev, store, outcome):
    head = _configured(repo)
    fake_roborev([_override(7, head, "opencode", HOSTED)])
    code, out, err = _record(repo, head, outcome)
    assert code == 0, out + err
    assert _outcome(repo) == outcome


@pytest.mark.parametrize("where", ["repo", "global", "backup"])
def test_a_configured_route_passes(repo, fake_roborev, store, where):
    head = _configured(repo)
    model, agent = CONFIGURED, "kilo"
    if where == "global":
        agent, model = "codex", "other/model"
        (store / "config.toml").write_text(f"default_agent='{agent}'\ndefault_model='{model}'\n")
    elif where == "backup":
        model = "lanhost/vendor/backup"
        with (repo / ".roborev.toml").open("a") as fh:
            fh.write(f"backup_agent = 'kilo'\nbackup_model = '{model}'\n")
    fake_roborev([_job(7, head, agent, model)])
    code, out, err = _record(repo, head)
    assert code == 0, out + err
    assert _outcome(repo) == "passed"


def test_an_edit_of_the_worktrees_copy_configures_nothing(repo, fake_roborev, store):
    head = _configured(repo)
    tree = repo / fold(EventLog(repo).read_all(), strict=False).items["T1"].worktree
    (tree / ".roborev.toml").write_text(f"agent = 'opencode'\nmodel = '{HOSTED}'\n")
    fake_roborev([_override(7, head, "opencode", HOSTED)])
    code, out, err = _record(repo, head)
    assert code == 3, out + err


def test_with_nothing_configured_an_override_still_clears_nothing(repo, fake_roborev, store):
    head = _item(repo)
    fake_roborev([_override(7, head, "opencode", HOSTED)])
    code, out, err = _record(repo, head)
    assert code == 3, out + err


def test_a_config_that_cannot_be_read_is_not_a_configured_route(repo, fake_roborev, store):
    head = _item(repo)
    (repo / ".roborev.toml").write_text("agent = \n")
    fake_roborev([_job(7, head, "kilo", CONFIGURED)])
    code, out, err = _record(repo, head)
    assert code == 3, out + err
    assert "could not be read" in out + err


@pytest.mark.parametrize(
    "command",
    [
        f"roborev review abc1234 --agent opencode --model {HOSTED} --wait",
        f"timeout 600 /x/bin/roborev review --model={HOSTED}",
        "roborev review --agent=opencode abc1234",
    ],
)
def test_the_override_in_the_recorded_command_is_refused_without_a_sha(
    repo, fake_roborev, store, command
):
    _configured(repo)
    code, out, err = _record(repo, "", "passed", "--command", command, "--exit-code", "0")
    assert code == 3, out + err
    assert _outcome(repo) == ""


def test_the_authors_own_model_refusal_does_not_invite_an_improvised_route(repo, store):
    """What led the lane there: told only to "pass the model that reviewed", it picked one."""
    _configured(repo)
    code, out, err = run_cli(repo, "session", "start", "--model", "claude-opus-5-5", agent="impl")
    assert code == 0, out + err
    code, out, err = _record(repo, "", "passed", "--model", "claude-opus-5-5")
    assert code == 3, out + err
    said = out + err
    assert "--agent" in said and "unavailable" in said, said


@pytest.mark.parametrize("config", ["", f"model = '{CONFIGURED}'\n"])
def test_an_agent_override_no_configuration_names_is_refused(repo, fake_roborev, store, config):
    _item(repo)
    (repo / ".roborev.toml").write_text(config)
    command = "roborev review abc1234 --agent opencode"
    code, out, err = _record(repo, "", "passed", "--command", command, "--exit-code", "0")
    assert code == 3, out + err


@pytest.mark.parametrize("config", ["", f"model = '{CONFIGURED}'\n"])
def test_a_job_whose_agent_nothing_names_is_refused(repo, fake_roborev, store, config):
    """roborev's job record does not say whether the agent was asked for: unnamed is unnamed."""
    head = _item(repo)
    (repo / ".roborev.toml").write_text(config)
    fake_roborev([_job(7, head, "opencode", CONFIGURED if config else "")])
    code, out, err = _record(repo, head)
    assert code == 3, out + err
    assert _outcome(repo) == ""


@pytest.mark.parametrize("config", ["", f"model = '{CONFIGURED}'\n"])
def test_a_typed_roborev_command_with_no_configured_agent_is_refused(repo, store, config):
    """No sha, so no job; no override: still nothing says which route this project means."""
    _item(repo)
    (repo / ".roborev.toml").write_text(config)
    command = "roborev review abc1234"
    code, out, err = _record(repo, "", "passed", "--command", command, "--exit-code", "0")
    assert code == 3, out + err
    assert _outcome(repo) == ""


def test_a_typed_roborev_command_through_the_configured_agent_is_recorded(repo, store):
    _configured(repo)
    command = "roborev review abc1234"
    code, out, err = _record(repo, "", "passed", "--command", command, "--exit-code", "0")
    assert code == 0, out + err


def test_a_finished_job_that_names_no_agent_clears_nothing(repo, fake_roborev, store):
    head = _configured(repo)
    fake_roborev([_job(7, head, "", CONFIGURED)])
    code, out, err = _record(repo, head)
    assert code == 3, out + err
    assert _outcome(repo) == ""


@pytest.mark.parametrize("agent", ["", "opencode"])
def test_a_typed_command_never_masks_the_job_that_ran(repo, fake_roborev, store, agent):
    """A good command line beside a finished job: the job is what ran."""
    head = _configured(repo)
    fake_roborev([_job(7, head, agent, "")])
    command = "roborev review abc1234 --wait"
    code, out, err = _record(repo, head, "passed", "--command", command, "--exit-code", "0")
    assert code == 3, out + err
    assert _outcome(repo) == ""
