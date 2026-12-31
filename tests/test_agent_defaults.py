"""A command run under an agent identity uses what that agent already holds.

Two bugs filed from home-simulator, one shape: the identity was known and its own
records were ignored.

* B226d8db6e8 -- `ddflow --agent X brief` was headed `Current: <top ready item>`, an
  item X never claimed, while X held a live lease on another. The brief now leads with
  the agent's own lease; with several it says so and lists them; only an agent holding
  nothing gets the top ready item, and then as "Suggested next", never "Current".
* B7a5c63e3d2 -- `ddflow --agent X complete` without `--model` judged reviewer
  independence against an EMPTY author model, though X had declared its model at
  `session start`. It now defaults from X's open session; when nothing names the model
  the refusal says to pass `--model`, instead of quoting `''`.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import pass_pipeline, run_cli
from helpers import checks_have_commands, run_checks
from helpers import rpc_call as _call

from ddflow.infra.log import EventLog
from ddflow.surfaces.mcp import Server


def _text(result: dict) -> str:
    return "\n".join(c.get("text", "") for c in result.get("content", []))


def _queue(repo: Path) -> None:
    run_cli(repo, "init")
    # C11 first: it is the top ready item, the one the bug showed as Current.
    run_cli(repo, "task", "add", "C11", "--title", "top ready item", "--globs", "c.py")
    run_cli(repo, "task", "add", "T2", "--title", "the claimed one", "--globs", "b.py")
    run_cli(repo, "task", "add", "T3", "--title", "another claimed one", "--globs", "d.py")


# ---------------------------------------------------------------- B226d8db6e8: brief


def test_brief_current_is_the_agents_own_lease_not_the_top_ready_item(repo):
    _queue(repo)
    code, out, err = run_cli(repo, "claim", "T2", agent="impl")
    assert code == 0, out + err

    code, out, err = run_cli(repo, "brief", agent="impl")
    assert code == 0, out + err
    assert "## Current: T2" in out, out
    assert "Current: C11" not in out, out

    code, out, _ = run_cli(repo, "--json", "brief", agent="impl")
    assert json.loads(out)["item"] == "T2"


def test_brief_with_several_leases_says_so_and_lists_them(repo):
    _queue(repo)
    # Claimed against id order, so "most recent claim" and "highest id" disagree.
    for iid in ("T3", "T2"):
        code, out, err = run_cli(repo, "claim", iid, agent="impl")
        assert code == 0, out + err

    code, out, _ = run_cli(repo, "brief", agent="impl")
    assert code == 0
    assert "You hold 2 leases" in out, out
    assert "`T2`" in out and "`T3`" in out, out
    assert "Current: C11" not in out, out
    # The most recent claim is the one in focus.
    assert "## Current: T2" in out, out


def test_brief_for_an_agent_holding_nothing_suggests_rather_than_claims(repo):
    _queue(repo)
    run_cli(repo, "claim", "T2", agent="someone-else")

    code, out, _ = run_cli(repo, "brief", agent="idle")
    assert code == 0
    assert "## Current" not in out, out
    assert "## Suggested next: C11" in out, out


def test_brief_item_flag_still_names_the_current_item(repo):
    _queue(repo)
    run_cli(repo, "claim", "T2", agent="impl")
    code, out, _ = run_cli(repo, "brief", "--item", "T3", agent="impl")
    assert code == 0
    assert "## Current: T3" in out, out


def test_mcp_brief_under_as_agent_follows_the_same_rule(repo):
    _queue(repo)
    srv = Server(repo)
    claimed = _call(srv, "ddflow_claim", id="T2", as_agent="impl")
    assert claimed["_meta"]["exit"] == 0, claimed

    text = _text(_call(srv, "ddflow_brief", as_agent="impl"))
    assert "## Current: T2" in text, text
    assert "Current: C11" not in text, text

    idle = _text(_call(srv, "ddflow_brief", as_agent="idle"))
    assert "## Current" not in idle, idle
    assert "## Suggested next: C11" in idle, idle


# ------------------------------------------------------ B7a5c63e3d2: complete --model


def _ready_to_complete(repo: Path, monkeypatch, agent: str) -> None:
    monkeypatch.setenv("DDFLOW_AGENT", agent)
    code, out, err = run_cli(repo, "claim", "T2")
    assert code == 0, out + err
    # `implement` will not pass over an empty branch (fix-B31c0109012): commit something.
    tree = Path(next(ln.split(":", 1)[1].strip() for ln in out.splitlines() if "worktree:" in ln))
    (tree / "b.py").write_text("b = 1\n")
    for git in (["add", "b.py"], ["commit", "-qm", "T2"]):
        subprocess.run(["git", "-C", str(tree), *git], check=True, capture_output=True)
    pass_pipeline(repo, "T2", omit=("merge",))  # cross-family reviewer: gemini-2.5-pro
    checks_have_commands(repo)
    run_checks(repo, agent, "T2")
    code, out, err = run_cli(repo, "merge", "T2")  # `complete` refuses work that never landed
    assert code == 0, out + err


def test_complete_defaults_the_author_model_from_the_agents_open_session(repo, monkeypatch):
    _queue(repo)
    code, out, err = run_cli(repo, "session", "start", "--model", "claude-opus", agent="impl")
    assert code == 0, out + err
    _ready_to_complete(repo, monkeypatch, "impl")

    code, out, err = run_cli(repo, "--json", "complete", "T2")
    assert code == 0, out + err
    body = json.loads(out)
    assert "anthropic" in body["independence"], body["independence"]


def test_complete_does_not_borrow_another_agents_session_model(repo, monkeypatch):
    _queue(repo)
    run_cli(repo, "session", "start", "--model", "claude-opus", agent="other")
    _ready_to_complete(repo, monkeypatch, "impl")

    code, out, err = run_cli(repo, "complete", "T2")
    assert code == 3, out + err
    assert "pass `--model <author model>`" in out + err, out + err
    assert "model ''" not in out + err, out + err


def test_complete_explicit_model_wins_over_the_session(repo, monkeypatch):
    _queue(repo)
    # The session names the REVIEWER's family; the explicit author model must decide.
    # (`--reviewer-model`: a plain --model in the session's family is refused on a
    # reviewer gate, B1979dac602.)
    run_cli(repo, "session", "start", "--model", "claude-opus", agent="impl")
    _ready_to_complete(repo, monkeypatch, "impl")
    code, out, err = run_cli(
        repo,
        "gate",
        "record",
        "T2",
        "critic",
        "--evidence",
        "x",
        "--reviewer-model",
        "claude-sonnet",
    )
    assert code == 0, out + err
    code, out, err = run_cli(repo, "complete", "T2", "--model", "gemini-2.5-pro")
    assert code == 0, out + err


def test_complete_says_the_author_model_came_from_the_session(repo, monkeypatch):
    """The read-from-session default alone is invisible later: the completion must say
    WHERE the author model came from (B-complete-requires-model-even-when-recorded)."""
    _queue(repo)
    code, out, err = run_cli(repo, "session", "start", "--model", "claude-opus", agent="impl")
    assert code == 0, out + err
    _ready_to_complete(repo, monkeypatch, "impl")

    code, out, err = run_cli(repo, "--json", "complete", "T2")
    assert code == 0, out + err
    body = json.loads(out)
    assert body["author_model"] == "claude-opus", body
    assert body["model_source"] == "session", body
    done = [e for e in EventLog(repo).read_all() if e.kind == "item.completed"]
    assert done[-1].data.get("model_source") == "session", done[-1].data


def test_complete_says_the_author_model_came_from_the_flag(repo, monkeypatch):
    _queue(repo)
    _ready_to_complete(repo, monkeypatch, "impl")  # cross-family reviewer: gemini-2.5-pro

    code, out, err = run_cli(repo, "--json", "complete", "T2", "--model", "claude-opus")
    assert code == 0, out + err
    body = json.loads(out)
    assert body["author_model"] == "claude-opus", body
    assert body["model_source"] == "flag", body
    done = [e for e in EventLog(repo).read_all() if e.kind == "item.completed"]
    assert done[-1].data.get("author_model") == "claude-opus", done[-1].data


def test_complete_reads_the_model_the_session_declared_even_after_it_ended(repo, monkeypatch):
    """The declaration is the record, not its liveness: an agent that ended its session
    (the driver's close step) still declared this model under its identity."""
    _queue(repo)
    code, out, err = run_cli(
        repo, "--json", "session", "start", "--model", "claude-opus", agent="impl"
    )
    assert code == 0, out + err
    sid = json.loads(out)["session"]
    _ready_to_complete(repo, monkeypatch, "impl")
    code, out, err = run_cli(repo, "session", "end", sid, agent="impl")
    assert code == 0, out + err

    code, out, err = run_cli(repo, "--json", "complete", "T2")
    assert code == 0, out + err
    body = json.loads(out)
    assert body["author_model"] == "claude-opus", body
    assert body["model_source"] == "session", body


def test_a_later_session_with_no_model_does_not_resurrect_an_older_declaration(repo, monkeypatch):
    """The agent's LATEST session speaks last: reaching past a newer empty session would
    re-attribute the older session's model to an author that never declared it twice."""
    _queue(repo)
    for with_model in (True, False):
        line = (
            ["session", "start", "--model", "claude-opus"] if with_model else ["session", "start"]
        )
        code, out, err = run_cli(repo, "--json", *line, agent="impl")
        assert code == 0, out + err
        run_cli(repo, "session", "end", json.loads(out)["session"], agent="impl")
    _ready_to_complete(repo, monkeypatch, "impl")

    code, out, err = run_cli(repo, "complete", "T2")
    assert code == 3, out + err
    assert "pass `--model <author model>`" in out + err, out + err


def test_the_latest_session_speaks_last_even_over_an_older_open_one(repo, monkeypatch):
    """The critic's case: an older session with a model stays OPEN while a newer session
    declared no model -- the newest declaration, empty or not, is what the agent says now."""
    _queue(repo)
    code, out, err = run_cli(repo, "session", "start", "--model", "claude-opus", agent="impl")
    assert code == 0, out + err
    code, out, err = run_cli(repo, "--json", "session", "start", agent="impl")
    assert code == 0, out + err
    _ready_to_complete(repo, monkeypatch, "impl")

    code, out, err = run_cli(repo, "complete", "T2")
    assert code == 3, out + err
    assert "pass `--model <author model>`" in out + err, out + err


def test_the_human_completion_names_the_author_model_source(repo, monkeypatch):
    _queue(repo)
    _ready_to_complete(repo, monkeypatch, "impl")  # cross-family reviewer: gemini-2.5-pro

    code, out, err = run_cli(repo, "complete", "T2", "--model", "claude-opus")
    assert code == 0, out + err
    assert "author model: claude-opus (from --model)" in out + err, out + err


def test_mcp_complete_defaults_from_the_session_started_over_mcp(repo, monkeypatch):
    _queue(repo)
    srv = Server(repo)
    started = _call(srv, "ddflow_session_start", model="claude-opus", as_agent="impl")
    assert started["_meta"]["exit"] == 0, started
    _ready_to_complete(repo, monkeypatch, "impl")

    done = _call(srv, "ddflow_complete", id="T2", as_agent="impl")
    assert done["_meta"]["exit"] == 0, _text(done)
