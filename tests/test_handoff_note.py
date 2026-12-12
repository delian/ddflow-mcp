"""SC-handoff-note: every pause carries its reason, owner, next step and owed gates/approvals."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from conftest import run_cli

from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import pause_note as HO

AGENT = "lane-a"
NOTE = "review round pending"


def _git(tree, *args) -> str:
    return subprocess.run(
        ["git", "-C", str(tree), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _claimed(repo, item="T1") -> Path:
    assert run_cli(repo, "init")[0] == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    assert run_cli(repo, "task", "add", item, "--title", item, "--globs", "a.py")[0] == 0
    code, out, err = run_cli(repo, "--agent", AGENT, "--json", "claim", item)
    assert code == 0, out + err
    return Path(json.loads(out)["worktree"])


def _ask(repo, ask_id="Qowed1", item="T1") -> None:
    EventLog(repo).append(
        "ask.requested",
        ask_id,
        {
            "id": ask_id,
            "type": "approval",
            "verb": "review",
            "subject": f"review {item}",
            "text": "one more round",
            "expires_at": "2099-01-01T00:00:00Z",
            "canon": json.dumps({"item": item, "verb": "review"}),
        },
    )


def _show(repo, *extra):
    return run_cli(repo, *extra, "show", "T1")


def test_pause_shows_who_when_why_next_and_owed(repo):
    _claimed(repo)
    run_cli(
        repo,
        "--agent",
        AGENT,
        "gate",
        "record",
        "T1",
        "rules",
        "--outcome",
        "failed",
        "--reason",
        "x",
    )
    _ask(repo)
    code, _o, err = run_cli(
        repo, "--agent", AGENT, "pause", "T1", "--note", NOTE, "--next", "rerun rubber_duck"
    )
    assert code == 0, err
    code, out, _e = _show(repo)
    assert code == 0
    line = next(ln for ln in out.splitlines() if ln.lstrip().startswith("why"))
    assert f"paused by {AGENT} at " in line
    assert f": {NOTE}" in line and "; next: rerun rubber_duck" in line
    owed = line.split("owed: ", 1)[1]
    assert owed.startswith("approval Qowed1, ")  # the person's ask first, then the gates
    assert "rubber_duck" in owed and "research" in owed


def test_pause_without_next_generates_one_from_the_gate_state(repo):
    _claimed(repo)
    assert run_cli(repo, "--agent", AGENT, "pause", "T1", "--note", NOTE)[0] == 0
    p = fold(EventLog(repo).read_all(), strict=False).items["T1"].paused
    assert "ddflow claim T1" in p["next"]
    assert p["owed"] and "research" in p["owed"][0]


def test_show_json_carries_the_handoff(repo):
    _claimed(repo)
    run_cli(repo, "--agent", AGENT, "pause", "T1", "--note", NOTE, "--next", "go")
    _code, out, _e = run_cli(repo, "--json", "show", "T1")
    h = json.loads(out)["handoff"]
    assert h["by"] == AGENT and h["reason"] == NOTE and h["next"] == "go" and h["owed"]


def test_an_old_pause_event_without_the_new_fields_still_renders(repo):
    _claimed(repo)
    EventLog(repo).append("item.paused", "T1", {"note": "old note", "holder": AGENT})
    assert run_cli(repo, "--agent", AGENT, "release", "T1")[0] == 0
    code, out, _e = _show(repo)
    assert code == 0
    line = next(ln for ln in out.splitlines() if ln.lstrip().startswith("why"))
    assert "old note" in line and "next:" not in line and "owed:" not in line


def test_unpaused_item_shows_no_handoff(repo):
    _claimed(repo)
    assert "handoff" not in _show(repo)[1]


def test_line_is_pure_and_bounded():
    p = {
        "by": "a",
        "at": "2026-12-09T10:00:00Z",
        "note": "n",
        "next": "x",
        "owed": list("abcdefgh"),
    }
    text = HO.line(p, listed=3)
    assert "owed: a, b, c (+5 more)" in text and text.startswith("paused by a at 2026-12-09T10:00")


def test_the_cap_never_cuts_a_pending_approval():
    asks = [f"approval Q{i}" for i in range(1, 7)]
    text = HO.line({"by": "a", "at": "t", "note": "n", "owed": [*asks, "g1", "g2"]}, listed=1)
    assert (
        all(a in text for a in asks) and "g1" in text and "g2" not in text and "(+1 more)" in text
    )


def test_the_listing_cap_is_the_configured_knob(repo):
    _claimed(repo)
    run_cli(repo, "config", "--set", "lease.pause_listed_files", "2")
    run_cli(repo, "--agent", AGENT, "pause", "T1", "--note", NOTE)
    _code, out, _e = _show(repo)
    line = next(ln for ln in out.splitlines() if ln.lstrip().startswith("why"))
    assert "owed: research, rules (+" in line
