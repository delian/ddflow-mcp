"""AWY-window through its doors: `ddflow away` and `ddflow_session action=away`, and the pins door,
which a window arms without `[approvals].policy` naming the rule."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _templates import installed_project
from approvals_policy_support import _a_person_fixture  # noqa: F401
from away_support import CHATS, SOFIA, answer_open, say_in_chat, state_of
from conftest import run_cli
from helpers import git
from test_approvals_standing_pins import RECIPES

from ddflow.api import away as AWAY
from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.infra.log import EventLog

REFUSED = 3
NIGHT = ("--from", "22:00", "--until", "07:30")


@pytest.fixture
def proj(repo):
    installed_project(repo)
    chats = str(repo / ".ddflow" / "local" / CHATS)
    for key, value in (
        ("away.enabled", "true"),
        ("away.timezone", SOFIA),
        ("approvals.transcript_dirs", json.dumps([chats])),
    ):
        code, out, err = run_cli(repo, "config", "--set", key, value, "--local")
        assert code == 0, out + err
    return repo


def _kinds(repo) -> list[str]:
    return [e.kind for e in EventLog(repo, "probe").read_all()]


def _asked(text: str) -> str:
    return re.search(r"--approval (Q\w+)", text).group(1)


def test_plan_says_everything_and_writes_nothing(proj):
    before = _kinds(proj)
    code, out, err = run_cli(proj, "away", "plan", *NIGHT, "--profile", "standard", agent="bot")
    assert code == 0, err
    for must in ("22:00", "07:30", SOFIA, "standard", "complete.force", "at most 1", "never", "ready now"):  # fmt: skip
        assert must in out, must
    assert _kinds(proj) == before


@pytest.mark.parametrize("agent", ["bot", ""])
def test_open_asks_and_opens_nothing_whoever_runs_it(proj, agent):
    code, _out, err = run_cli(proj, "away", "open", *NIGHT, agent=agent)
    assert code == REFUSED and "ddflow approvals ask Q" in err
    assert "away.opened" not in _kinds(proj)
    again = run_cli(proj, "away", "open", *NIGHT, agent=agent)[2]
    assert _asked(again) == _asked(err), "the same window is asked for once"


def _answered(repo, ask_id: str) -> None:
    """The person answers in chat, and the agent has it recorded, as its instructions say."""
    say_in_chat(repo, ask_id)
    code, out, err = run_cli(repo, "approvals", "attest", ask_id, agent="bot")
    assert code == 0, out + err


def test_an_agent_cannot_attest_an_answer_nobody_gave(proj):
    ask_id = _asked(run_cli(proj, "away", "open", "--for", "8h", agent="bot")[2])
    assert run_cli(proj, "approvals", "attest", ask_id, agent="bot")[0] != 0
    assert run_cli(proj, "away", "open", "--approval", ask_id, agent="bot")[0] == REFUSED


def test_the_whole_way_from_the_question_to_the_end(proj):
    ask_id = _asked(run_cli(proj, "away", "open", "--for", "8h", agent="bot")[2])
    code, _out, err = run_cli(proj, "away", "open", "--approval", ask_id, agent="bot")
    assert code == REFUSED and "not answered" in err
    _answered(proj, ask_id)
    code, out, err = run_cli(proj, "away", "open", "--approval", ask_id, agent="bot")
    assert code == 0 and "opened" in out, err
    assert _kinds(proj).count("away.opened") == 1
    assert run_cli(proj, "away", "open", "--approval", ask_id, agent="bot")[0] == 0
    assert _kinds(proj).count("away.opened") == 1, "saying it twice records it once"
    code, out, _e = run_cli(proj, "away", "status")
    assert code == 0 and "away window open" in out and "0 used" in out and ask_id in out
    assert "away window open" in run_cli(proj, "doctor")[1]
    assert run_cli(proj, "away", "end", "--why", "back", agent="bot")[0] == 0
    assert "no away window" in run_cli(proj, "away", "status")[1]
    code, _out, err = run_cli(proj, "away", "open", "--approval", ask_id, agent="bot")
    assert code == REFUSED and "ended" in err


def test_ending_also_voids_an_answer_nobody_used_yet(proj):
    ask_id = _asked(run_cli(proj, "away", "open", "--for", "8h", agent="bot")[2])
    _answered(proj, ask_id)
    assert run_cli(proj, "away", "end")[0] == 0
    assert run_cli(proj, "away", "open", "--approval", ask_id, agent="bot")[0] == REFUSED


def test_nothing_to_end_is_not_a_success(proj):
    assert run_cli(proj, "away", "end")[0] == 2


def test_while_switched_off_it_asks_nothing(repo):
    installed_project(repo)
    code, _out, err = run_cli(repo, "away", "open", "--for", "8h", agent="bot")
    assert code == REFUSED and "away.enabled" in err
    assert not asks_of(state_of(repo))


@pytest.mark.parametrize("length", ["8x", "h", "", "1e9h", "-2h", "nanh"])
def test_a_length_nobody_can_read_is_refused(proj, length):
    assert run_cli(proj, "away", "plan", f"--for={length}")[0] == 1


def test_the_tool_answers_as_the_command_does(proj):
    got = AWAY.away(proj, "plan", start="22:00", until="07:30", agent="bot")
    assert got.exit == 0 and got.data["plan"]["profile"] == "conservative"
    assert AWAY.away(proj, "open", length="8h", agent="bot").exit == REFUSED
    assert AWAY.away(proj, "status", agent="bot").data["open"] is False
    assert AWAY.away(proj, "opem", agent="bot").exit == 1, "a typing mistake is no status"


# --- the pins door ---------------------------------------------------------------------------------


@pytest.fixture
def pins(proj, monkeypatch):
    """T1 held by `bot`, a stale generated pin, an open window; `[approvals].policy` without the rule."""
    from ddflow.services import install_info as I

    monkeypatch.setattr(I, "foreign_launch_root", lambda: None)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    recipes = RECIPES.replace('"-c", "pass"]\nregen', '"-c", "import sys; sys.exit(1)"]\nregen')
    (proj / ".ddflow" / "pins.toml").write_text(recipes)
    git(proj, "add", ".ddflow/pins.toml")
    git(proj, "commit", "-qm", "recipes")
    with (proj / ".ddflow" / "local" / "config.toml").open("a") as fh:
        fh.write('\n[lease]\nshared_globs = ["knobs.md"]\n[pins]\nderived = []\n')
    run_cli(proj, "task", "add", "T1", "--title", "t", "--globs", "t.py")
    assert run_cli(proj, "claim", "T1", "--no-worktree", agent="bot")[0] == 0
    cfg = Config.load(proj)
    assert "pins_regenerate" not in cfg.approvals.policy
    asked = AWAY.away(proj, "open", length="8h", agent="bot").data["id"]
    answer_open(proj, cfg, asked)
    assert AWAY.away(proj, "open", approval=asked, agent="bot").exit == 0
    return proj


def _regenerate(repo):
    from ddflow.api import pin_files as PF

    before = set(asks_of(state_of(repo)))
    PF.pins_regenerate(repo, only="readme-knobs", agent="bot", start=repo)
    return [r for i, r in asks_of(state_of(repo)).items() if i not in before]


def test_the_window_answers_a_pin_the_agent_did_not_touch(pins):
    (row,) = _regenerate(pins)
    assert row["answered_by"] == "policy:pins_regenerate"


def test_an_edited_recipe_goes_to_a_person_window_or_not(pins):
    """A recipe is a program: in an agent's own words it is not the one the operator allowed."""
    recipes = pins / ".ddflow" / "pins.toml"
    recipes.write_text(recipes.read_text().replace('"pass"', '"print(1)"'))
    (row,) = _regenerate(pins)
    assert row["state"] == "pending" and not row["policy"], row
