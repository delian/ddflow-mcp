"""`ddflow review <id> <gate>` takes the gate positionally like every other gate command
(DX-review-gate-positional); it used to fail with 'review takes one item id'."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli


def test_the_gate_may_follow_the_item_positionally(repo):
    assert run_cli(repo, "init")[0] == 0
    _code, out, err = run_cli(repo, "review", "NOPE", "rubber_duck")
    assert "takes one item id" not in out + err, out + err


def test_the_positional_gate_reaches_the_review_as_its_gate(repo, monkeypatch):
    from types import SimpleNamespace as NS

    from ddflow.surfaces.commands import review as R

    seen = {}

    def fake(_repo, **kw):
        seen.update(kw)
        from ddflow.core import outcome as O

        return O.ok("review", reviewer="x")

    monkeypatch.setattr(R.A, "review", fake)
    a = NS(id=["T1", "rubber_duck"], gate="", intent="", context="", base="", commit="",
           branch="", chunk=None, delta=False, force=False, reason="", finding=None,
           refuted=None, confirmed=None, probe=None)  # fmt: skip
    c = NS(repo=repo, _start=repo, json=False, requested_agent="")
    assert R.cmd_review(a, c) == 0
    assert (seen["item"], seen["gate"]) == ("T1", "rubber_duck")


def test_two_different_gates_are_refused(repo, capsys):
    from types import SimpleNamespace as NS

    from ddflow.surfaces.commands import review as R

    a = NS(
        id=["T1", "critic"],
        gate="rubber_duck",
        finding=None,
        refuted=None,
        confirmed=None,
        probe=None,
    )
    assert R.cmd_review(a, NS(repo=repo, json=False)) == 1
    assert "twice" in capsys.readouterr().err


def test_flag_like_agent_token_after_review_is_refused_and_never_recorded(repo):
    """B98798c8b54: a flag-like token (such as '--agent <name>' passed as one argument or
    after --gate) must be refused with a clear message and never recorded as a gate."""
    import json

    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "phase", "add", "P1", "--title", "p")[0] == 0
    assert run_cli(repo, "task", "add", "T1", "--phase", "P1", "--title", "t", "--new")[0] == 0

    for argv, expected in (
        (("review", "T1", "--agent myagent"), "--agent myagent"),
        (("review", "T1", "--gate", "--agent myagent"), "--agent myagent"),
        (("review", "T1", "--gate", "--agent", "myagent"), "expected one argument"),
        (("review", "T1", "--", "--agent"), "--agent"),
        (("review", "--agent myagent"), "--agent myagent"),
    ):
        code, out, err = run_cli(repo, *argv)
        assert code != 0, (argv, out, err)
        combined = out + err
        assert expected in combined and "gate" in combined.lower(), (argv, combined)
        assert "Recording UNAVAILABLE" not in combined, (argv, combined)

    raw_events = [
        json.loads(line)
        for p in (repo / ".ddflow" / "events").glob("*.jsonl")
        for line in p.read_text().splitlines()
        if line.strip()
    ]
    assert not any(ev.get("kind", "").startswith("gate.") for ev in raw_events), raw_events
    assert not any(
        str(ev.get("agent") or "").startswith("-")
        or str((ev.get("data") or {}).get("gate") or "").startswith("-")
        for ev in raw_events
    ), raw_events

    # Separate-token `--agent myagent` after `review` is accepted by
    # `_accept_global_options_anywhere` as the agent identity, never as a gate name.
    run_cli(repo, "review", "T1", "--agent", "myagent")
    myagent_events = [
        json.loads(line)
        for line in (repo / ".ddflow" / "events" / "myagent.jsonl").read_text().splitlines()
        if line.strip()
    ]
    gate_events = [ev for ev in myagent_events if str(ev.get("kind") or "").startswith("gate.")]
    assert gate_events and all(
        (ev.get("data") or {}).get("gate") == "critic" for ev in gate_events
    ), gate_events


def test_leading_dash_item_after_double_dash_is_still_accepted(repo):
    """Explicit `--` marks a leading-dash positional as an item id, not a stray flag."""
    assert run_cli(repo, "init")[0] == 0
    _code, out, err = run_cli(repo, "review", "--", "--detach")
    combined = out + err
    assert "looks like a flag" not in combined, combined
    assert "no such item '--detach'" in combined, combined


