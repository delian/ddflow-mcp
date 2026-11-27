"""B-hy-stop-hooks: the session-END hook leaves the agent's items correct (`ddflow stop --auto`).

Decision D-stop-auto-at-session-end-2026-11-26: the canonical `session_end` event (Claude Code and
Gemini SessionEnd, kilo/opencode `session.deleted`) pauses what the hook's agent holds and lands
nothing; the per-turn `stop` event (Claude Stop, kilo/opencode `session.idle`) pauses nothing (a turn
end is not a session end; continuing or stopping there is P-agent-parity.continuation's call). Two
sessions sharing one identity: the one ending does not pause the other's work. Knob
[session].stop_at_end auto|off. Driven through the real CLI entry point the harness hooks call.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cli_helpers import run_cli

AGENT = "lane-a"
ITEM = "X-1"
#: The harnesses whose descriptor maps the canonical session_end and per-turn stop events, and
#: the key the hook's stdin names the session by. kilo/opencode have no project-level plugin
#: routing session.deleted / session.idle to `ddflow hooks run` yet (XA-opencode-project-plugin):
#: the entry point is pinned here with the payload that plugin will send.
HARNESSES = {
    "claude": "session_id",
    "gemini": "session_id",
    "kilo": "session_id",
    "opencode": "session_id",
}


def _hook(
    repo: Path, event: str, harness: str, sid: str, agent: str = AGENT, reason: str = "exit"
) -> tuple[int, str, str]:
    payload = {HARNESSES[harness]: sid, "reason": reason, "cwd": str(repo), "prompt": "go on"}
    p = subprocess.run(
        [sys.executable, "-m", "ddflow", "--repo", str(repo), "--agent", agent, "hooks", "run",
         event, "--harness", harness],
        input=json.dumps(payload), capture_output=True, text=True, cwd=repo, timeout=300,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    )  # fmt: skip
    return p.returncode, p.stdout, p.stderr


def _show(repo: Path, item: str = ITEM) -> dict:
    _c, out, _e = run_cli(repo, "--json", "show", item)
    return json.loads(out)


def _paused(repo: Path) -> list[dict]:
    return [
        json.loads(ln)
        for f in (repo / ".ddflow" / "events").glob("*.jsonl")
        for ln in f.read_text().splitlines()
        if '"item.paused"' in ln and json.loads(ln)["kind"] == "item.paused"
    ]


@pytest.fixture
def held(repo, monkeypatch, tmp_path):
    """An initialised project where AGENT holds ITEM in its worktree, with uncommitted work."""
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    (tmp_path / "gitconfig").write_text("[user]\n\tname = t\n\temail = t@example.com\n")
    run_cli(repo, "init")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "adopt", "--no-verify"], check=True)
    run_cli(repo, "task", "add", ITEM, "--title", "work", "--globs", "src/*.py")
    code, out, err = run_cli(repo, "--json", "claim", ITEM, agent=AGENT)
    assert code == 0, out + err
    wt = Path(json.loads(out)["worktree"])
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "wip.py").write_text("x = 1\n")
    return repo


def _set(repo: Path, key: str, value: str) -> None:
    code, out, err = run_cli(repo, "config", key, value)
    assert code == 0, out + err


@pytest.mark.parametrize("harness", list(HARNESSES))
def test_the_session_end_hook_pauses_what_the_agent_holds(held, harness):
    code, _out, err = _hook(held, "session_end", harness, f"s-{harness}")
    assert code == 0, err
    it = _show(held)
    assert not (it.get("lease") or {}).get("holder"), it  # the lease is given back
    assert it["state"] == "open", it["state"]  # paused, never merged or completed
    paused = [e for e in _paused(held) if e["subject"] == ITEM]
    assert len(paused) == 1 and "stop --auto" in paused[0]["data"]["note"], paused
    branch = f"ddflow/{ITEM}"
    files = subprocess.run(
        ["git", "-C", str(held), "show", "--name-only", "--format=", branch],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    assert "src/wip.py" in files, files  # the WIP is committed on the item's branch, not lost


@pytest.mark.parametrize("harness", list(HARNESSES))
def test_the_per_turn_stop_hook_pauses_nothing(held, harness):
    code, _out, err = _hook(held, "stop", harness, f"s-{harness}")
    assert code == 0, err
    assert (_show(held).get("lease") or {}).get("holder") == AGENT
    assert _paused(held) == []


def test_another_open_session_of_the_same_agent_keeps_its_work(held):
    """Two sessions share one identity (the tree-derived default does this): the one ending must
    not pause what the live one is working on."""
    code, _o, err = _hook(held, "prompt", "claude", "s-live")  # the other session is active
    assert code == 0, err
    code, _o, err = _hook(held, "session_end", "claude", "s-ending")
    assert code == 0, err
    assert (_show(held).get("lease") or {}).get("holder") == AGENT
    assert _paused(held) == []
    assert "another open session" in err, err


def test_of_two_sessions_of_one_agent_the_last_to_end_pauses(held):
    """Each end re-reads the log after appending its own `session.ended`: the first end sees the
    other open and keeps the work, the last sees none open and pauses it."""
    for sid in ("s-a", "s-b"):
        assert _hook(held, "prompt", "claude", sid)[0] == 0
    assert _hook(held, "session_end", "claude", "s-a")[0] == 0
    assert (_show(held).get("lease") or {}).get("holder") == AGENT and _paused(held) == []
    code, _o, err = _hook(held, "session_end", "claude", "s-b")
    assert code == 0, err
    assert not (_show(held).get("lease") or {}).get("holder")
    assert [e["subject"] for e in _paused(held)] == [ITEM]


def test_a_sibling_end_that_lands_during_this_end_is_seen(held, monkeypatch):
    """The interleaving the post-append re-read exists for: the sibling's `session.ended` lands
    after this hook folded the log but before it decides. A decision on the first fold would
    see the sibling open and leave the work to a lapsing lease; the re-read sees it ended."""
    import importlib

    H = importlib.import_module("ddflow.api.setup.hooks")
    from ddflow.infra.log import EventLog

    assert _hook(held, "prompt", "claude", "s-sib")[0] == 0
    real = H.S.close_ended

    def close_and_sibling_ends(log, cfg, sid, events, st, reason):
        out = real(log, cfg, sid, events, st, reason)
        EventLog(held, AGENT).append(
            "session.ended", H.S.harness_sid("s-sib"), {"summary": "ended", "how": "ended"}
        )
        return out

    monkeypatch.setattr(H.S, "close_ended", close_and_sibling_ends)
    stdin = json.dumps({"session_id": "s-me", "reason": "exit", "cwd": str(held)})
    H._run_hook(held, "session_end", "claude", AGENT, stdin)
    assert [e["subject"] for e in _paused(held)] == [ITEM]


def test_the_harness_reason_reaches_the_log_only_as_its_fixed_word(held):
    """The reason is free text from the harness: the pause note keeps only the fixed word."""
    assert _hook(held, "session_end", "claude", "s-1", reason="free text 4242 from outside")[0] == 0
    (note,) = [e["data"]["note"] for e in _paused(held)]
    assert "4242" not in note and "(other)" in note, note


def test_a_refused_wip_commit_is_named_on_stderr(held):
    """A commit hook refuses the WIP: the item is still paused, its files stay in the tree and
    the hook's note says so, by item (never a silent "paused")."""
    hook = held / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho refused by the test hook >&2\nexit 1\n")
    hook.chmod(0o755)
    code, _o, err = _hook(held, "session_end", "claude", "s-1")
    assert code == 0, err
    assert [e["subject"] for e in _paused(held)] == [ITEM]
    assert f"{ITEM} kept its work uncommitted" in err, err


def test_the_knob_turns_it_off(held):
    _set(held, "session.stop_at_end", "off")
    code, _o, err = _hook(held, "session_end", "claude", "s-1")
    assert code == 0, err
    assert (_show(held).get("lease") or {}).get("holder") == AGENT
    assert _paused(held) == []


def test_an_agent_that_holds_nothing_ends_quietly(held):
    code, _o, err = _hook(held, "session_end", "claude", "s-other", agent="someone-else")
    assert code == 0 and "Traceback" not in err, err
    assert (_show(held).get("lease") or {}).get("holder") == AGENT


def test_a_sibling_that_starts_after_the_check_keeps_its_work(held, monkeypatch):
    """Be404de308f: the end hook found no open sibling, then a new session of the same agent
    started before `stop --auto` paused the shared item. `stop` re-asks the sibling question on
    its own fresh fold just before each pause, so the late sibling keeps the item."""
    import importlib

    H = importlib.import_module("ddflow.api.setup.hooks")
    from ddflow.infra.log import EventLog

    real = H._other_open_session
    calls = []

    def race(st, agent, sid):
        calls.append(sid)
        if len(calls) == 1:  # the hook's own check: nobody else yet ...
            EventLog(held, AGENT).append(
                "session.started", H.S.harness_sid("s-late"), {"tool": "hook", "cwd": str(held)}
            )  # ... and the sibling starts right after it
            return ""
        return real(st, agent, sid)

    monkeypatch.setattr(H, "_other_open_session", race)
    stdin = json.dumps({"session_id": "s-me", "reason": "exit", "cwd": str(held)})
    got = H._run_hook(held, "session_end", "claude", AGENT, stdin)
    note = str(getattr(got, "note", got))
    assert "failed" not in note, note  # the guard ran, it did not raise
    assert f"kept {ITEM}" in note, note
    assert len(calls) >= 2, calls  # asked again inside stop
    assert (_show(held).get("lease") or {}).get("holder") == AGENT
    assert _paused(held) == []


def test_a_peer_that_claims_the_item_after_the_check_is_not_paused_under(held, monkeypatch):
    """The ownership check is asked again under the append lock: a peer that took the item after
    stop's first fold (while the WIP was being saved) keeps it, and no pause is written."""
    import importlib

    H = importlib.import_module("ddflow.api.setup.hooks")
    LV = importlib.import_module("ddflow.api.lifecycle.leaving")
    real = LV._save

    from ddflow.core.model import fold
    from ddflow.infra.log import EventLog
    from ddflow.services import leases as L

    def save_then_peer_claims(repo, cfg, it):
        out = real(repo, cfg, it)
        # the claim is given back without a CLI call of AGENT (which would open a session)...
        log = EventLog(held, AGENT)
        lease = fold(log.read_all(), strict=False).items[ITEM].lease
        L.release_claim(log, ITEM, holder=AGENT, event=lease.event, note="handed over")
        # ... and a peer takes it before this stop takes the append lock
        assert run_cli(held, "--json", "claim", ITEM, agent="lane-b")[0] == 0
        return out

    monkeypatch.setattr(LV, "_save", save_then_peer_claims)
    stdin = json.dumps({"session_id": "s-me", "reason": "exit", "cwd": str(held)})
    H._run_hook(held, "session_end", "claude", AGENT, stdin)
    assert (_show(held).get("lease") or {}).get("holder") == "lane-b"
    assert [e for e in _paused(held) if e["subject"] == ITEM] == []
