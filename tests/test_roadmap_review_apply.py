"""Applying a roadmap review (RR-apply, D-roadmap-review-modes).

The pure planner first (`services.roadmap_review.apply`): findings replayed in order on a working
copy, one entry per changed item, a finding that no longer applies skipped with its reason. Then the
whole pass against a real repository: the mechanical classes are applied in one batch under a
snapshot, everything else is filed as a proposal, a rollback restores the items exactly and is
refused once one changed, a proposal applies only with the operator's approval, and the modes
`propose` and `off` change nothing.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from test_roadmap_review_check import item, queue

from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as APV
from ddflow.services.roadmap_review import apply as AP
from ddflow.services.roadmap_review import classes as C
from ddflow.services.roadmap_review import runs as RN
from ddflow.services.roadmap_review import snapshot as S


def fnd(kind: str, ids: list[str], op: dict | None) -> dict[str, Any]:
    return {"key": C.key_of(kind, ids, op), "kind": kind, "op": op}


def stale(iid: str, dep: str) -> dict:
    return fnd("stale_needs", [iid, dep], {"op": "needs_remove", "id": iid, "dep": dep})


def dup(d: str, keep: str) -> dict:
    return fnd("exact_duplicate", [d, keep], {"op": "abandon", "id": d, "repoint_to": keep})


# -- the planner ------------------------------------------------------------------------------


def test_one_entry_per_changed_item_even_when_two_findings_touch_it():
    snap = queue(
        item("A", needs=["GONE", "B"]),
        item("B"),
        item("B2"),
        item("C", needs=["GONE2", "B"]),
    )
    plan = AP.plan_ops([stale("C", "GONE2"), dup("B2", "B"), stale("A", "GONE")], snap)
    assert sorted(e["id"] for e in plan.entries) == ["A", "C"]
    by = {e["id"]: e for e in plan.entries}
    assert by["A"]["needs"] == ["B"] and by["C"]["needs"] == ["B"]
    assert plan.abandon == {"B2": "duplicate of B"}
    assert plan.skipped == [] and len(plan.applied) == 3


def test_a_duplicates_dependents_are_pointed_at_the_survivor_and_the_planned_removals_hold():
    snap = queue(item("K"), item("D"), item("X", needs=["D", "OLD"]), item("Y", needs=["D", "K"]))
    plan = AP.plan_ops([stale("X", "OLD"), dup("D", "K")], snap)
    by = {e["id"]: e for e in plan.entries}
    assert by["X"]["needs"] == ["K"]  # the stale need went, the duplicate became its survivor
    assert by["Y"]["needs"] == ["K"]  # D -> K without naming K twice
    assert by["X"]["allow_unknown_needs"] is True
    changes = {c["id"]: c for c in plan.changes}
    assert changes["Y"]["before"] == {"needs": ["D", "K"]} and changes["Y"]["keys"]


def test_a_claimed_dependent_or_a_cycle_skips_the_duplicate_with_the_reason():
    snap = queue(item("K"), item("D"), item("X", needs=["D"], claimed=True))
    plan = AP.plan_ops([dup("D", "K")], snap)
    assert plan.empty and "X" in plan.skipped[0]["why"] and "claimed" in plan.skipped[0]["why"]
    snap = queue(item("K", needs=["X"]), item("D"), item("X", needs=["D"]))
    plan = AP.plan_ops([dup("D", "K")], snap)
    assert plan.empty and "cycle" in plan.skipped[0]["why"]


def test_a_duplicate_with_open_children_is_not_abandoned_because_waves_would_move():
    snap = queue(item("K"), item("D"), item("C1", parent="D"), item("X", needs=["D"]))
    plan = AP.plan_ops([dup("D", "K")], snap)
    assert plan.empty and "open children" in plan.skipped[0]["why"]


def test_a_finding_that_no_longer_applies_after_an_earlier_one_is_skipped_not_forced():
    snap = queue(item("A", needs=["GONE"]))
    plan = AP.plan_ops([stale("A", "GONE"), stale("A", "GONE")], snap)
    assert len(plan.entries) == 1 and "no longer needs" in plan.skipped[0]["why"]
    plan = AP.plan_ops([fnd("phase_finished", ["P"], {"op": "complete_phase", "id": "P"})], queue())
    assert "gated act" in plan.skipped[0]["why"]
    plan = AP.plan_ops([fnd("stale_ref", ["A"], None)], queue(item("A")))
    assert "no change" in plan.skipped[0]["why"]


def test_a_finding_for_an_item_abandoned_as_a_duplicate_is_dropped_from_the_plan():
    snap = queue(item("K"), item("D", needs=["GONE"]))
    plan = AP.plan_ops([dup("D", "K"), stale("D", "GONE")], snap)
    assert (
        plan.abandon and not plan.entries and "abandoned as a duplicate" in plan.skipped[0]["why"]
    )


def test_glob_tag_and_priority_ops_replay_on_the_working_copy():
    snap = queue(item("A", globs=["old/a.py"], tags=["wave:2", "x"]))
    ops = [
        fnd(
            "moved_globs",
            ["A"],
            {"op": "globs", "id": "A", "before": ["old/a.py"], "after": ["new/a.py"]},
        ),
        fnd(
            "wave_restamp",
            ["A"],
            {"op": "tags", "id": "A", "add_tags": ["wave:1"], "remove_tags": ["wave:2"]},
        ),
        fnd("dx_priority", ["A"], {"op": "priority", "id": "A", "priority": 7}),
    ]
    plan = AP.plan_ops(ops, snap)
    (entry,) = plan.entries
    assert (
        entry["globs"] == ["new/a.py"]
        and entry["tags"] == ["x", "wave:1"]
        and entry["priority"] == 7
    )
    stale_glob = fnd(
        "moved_globs", ["A"], {"op": "globs", "id": "A", "before": ["zzz"], "after": ["q"]}
    )
    assert "no longer" in AP.plan_ops([stale_glob], snap).skipped[0]["why"]


def test_evidence_carries_each_items_before_state_and_the_digest_a_rollback_must_find():
    snap = queue(item("A", needs=["GONE"]), item("K"), item("D"))
    plan = AP.plan_ops([stale("A", "GONE"), dup("D", "K")], snap)
    ev = AP.evidence(plan, snap)
    (a,) = ev["applied"]
    assert a["before"] == {"needs": ["GONE"]} and a["after"] == {"needs": []}
    assert a["after_digest"] == S.digest({**snap["A"], "needs": []})
    (d,) = ev["abandoned"]
    assert d["into"] == "K" and d["after_digest"] == S.digest({**snap["D"], "state": "abandoned"})
    json.dumps(ev)  # it goes into the log


def test_a_rollback_plan_restores_what_was_recorded_and_names_what_changed_since():
    snap = queue(item("A", needs=["GONE"]), item("K"), item("D"))
    plan = AP.plan_ops([stale("A", "GONE"), dup("D", "K")], snap)
    ev = AP.evidence(plan, snap)
    after = {
        **snap,
        "A": {**snap["A"], "needs": []},
        "D": {**snap["D"], "state": "abandoned", "terminal": True},
    }
    back = AP.rollback_plan(ev, after)
    assert back.entries == [{"id": "A", "needs": ["GONE"], "allow_unknown_needs": True}]
    assert back.reopen == ["D"] and back.changed == []
    after["A"] = {**after["A"], "tags": ["claimed-by-someone"]}
    assert AP.rollback_plan(ev, after).changed == ["A"]


def test_the_graph_digest_ignores_a_claim_but_not_an_edge():
    snap = queue(item("A"), item("B"))
    base = S.graph_digest(snap)
    assert S.graph_digest({**snap, "A": {**snap["A"], "claimed": True}}) == base
    assert S.graph_digest({**snap, "A": {**snap["A"], "needs": ["B"]}}) != base


# -- the whole pass against a repository --------------------------------------------------------


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *APV.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


def _api(repo, **args):
    from ddflow.api import roadmap as R

    return R.review(repo, args)


def _log(repo):
    return EventLog(repo, "probe")


def _state(repo):
    return fold(_log(repo).read_all(), strict=False)


def _seed(repo):
    """D is done; A needs D (a stale need) and B; K and K2 are twins (K2 the newer); W needs K2."""
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P", "--title", "phase")
    for tid, extra in (
        ("D", []),
        ("A", ["--needs", "D"]),
        ("K", ["--globs", "k.py"]),
        ("K2", ["--globs", "k.py"]),
        ("W", ["--needs", "K2", "--globs", "w.py"]),
    ):
        title = "the twin task" if tid in ("K", "K2") else f"task {tid}"
        run_cli(repo, "task", "add", tid, "--phase", "P", "--title", title, "--globs",
                f"{tid.lower()}.py", *extra) if tid not in ("K", "K2") else run_cli(
            repo, "task", "add", tid, "--phase", "P", "--title", title, *extra)  # fmt: skip
    _log(repo).append("item.completed", "D", {"kind": "task"})


def _item(repo, iid):
    it = _state(repo).items[iid]
    return {
        "needs": list(it.needs),
        "state": it.state,
        "tags": list(it.tags),
        "globs": list(it.globs),
    }


def test_a_run_applies_the_mechanical_classes_and_files_the_rest_as_proposals(repo):
    _seed(repo)
    before = {i: _item(repo, i) for i in ("A", "K", "K2", "W")}
    out = _api(repo, action="run")
    assert out.exit == 0, out.reason
    d = out.data
    assert d["applied_findings"] >= 2 and d["run"].startswith("rv-")
    assert _item(repo, "A")["needs"] == []  # the stale need on the done D went
    assert _item(repo, "K2")["state"] == "abandoned" and _item(repo, "K")["state"] == "open"
    assert _item(repo, "W")["needs"] == ["K"]  # re-pointed to the survivor
    st = _state(repo)
    assert any(r["run"] == d["run"] for r in RN.runs(st) if r["subject"] == RN.APPLY)
    assert any(r["subject"] == RN.PASS for r in RN.runs(st))  # the cadence pass is recorded
    # nothing the lint calls a proposal was applied: the queue changed only by the mechanical set
    assert _item(repo, "K")["needs"] == before["K"]["needs"]
    assert _item(repo, "K")["globs"] == before["K"]["globs"]


def test_rollback_restores_every_item_exactly_and_reopens_the_duplicate(repo):
    _seed(repo)
    before = {i: _item(repo, i) for i in ("A", "K", "K2", "W")}
    run = _api(repo, action="run").data["run"]
    assert _item(repo, "K2")["state"] == "abandoned"
    out = _api(repo, action="rollback", id=run)
    assert out.exit == 0, out.reason
    assert {i: _item(repo, i) for i in before} == before
    again = _api(repo, action="rollback", id=run)
    assert again.exit == 2 and "already" in again.reason


def test_rollback_is_refused_once_an_item_changed_since_the_run(repo):
    _seed(repo)
    run = _api(repo, action="run").data["run"]
    run_cli(repo, "update", "A", "--add-tags", "touched")
    out = _api(repo, action="rollback", id=run)
    assert out.exit == 3 and "A" in out.reason and "changed since" in out.reason
    assert _item(repo, "K2")["state"] == "abandoned"  # nothing was half-restored


def test_a_run_never_touches_a_claimed_item(repo):
    _seed(repo)
    code, out, err = run_cli(
        repo, "claim", "A"
    )  # leases A: its stale need is the lint's skipped finding
    assert code == 0, (out, err)
    out = _api(repo, action="run")
    assert out.exit == 0
    assert "D" in _item(repo, "A")["needs"]
    assert any(s.get("kind") == "stale_needs" for s in out.data["skipped"])


def test_a_run_refuses_a_queue_that_changed_while_it_was_planned(repo):
    from ddflow.api import roadmap_apply as RA
    from ddflow.config import Config

    _seed(repo)
    st = _state(repo)
    cfg = Config.load(repo)
    snap, scope, _report, checked = RA._gather(cfg, st)
    mech, _props = RA._split(cfg, checked)
    plan = RA._plan_mechanical(cfg, st, snap, scope, mech, "rv-test")
    assert not plan.empty
    qd = S.graph_digest(snap)
    run_cli(repo, "update", "W", "--needs", "K")  # the graph moves after the plan
    out = RA._apply_plan(repo, cfg, "", "rv-test", plan, qd, snap, "test")
    assert out.exit == 3 and "changed" in out.reason
    assert _item(repo, "K2")["state"] == "open"  # nothing was written


def test_dry_run_changes_nothing_and_propose_and_off_apply_nothing(repo):
    _seed(repo)
    seen = {i: _item(repo, i) for i in ("A", "K2", "W")}
    out = _api(repo, action="run", dry_run=True)
    assert out.exit == 0 and out.data["dry_run"] and out.data["applied_findings"] >= 2
    assert {i: _item(repo, i) for i in seen} == seen and not _state(repo).cadences
    cfgfile = repo / ".ddflow" / "config.toml"
    cfgfile.parent.mkdir(exist_ok=True)
    for mode in ("propose", "off"):
        cfgfile.write_text(f'[roadmap]\nmode = "{mode}"\n')
        out = _api(repo, action="run")
        assert {i: _item(repo, i) for i in seen} == seen
        if mode == "off":
            assert out.exit == 2 and "off" in out.reason
        else:
            assert out.exit == 0 and out.data["applied_findings"] == 0
            assert any(
                p["kind"] == "stale_needs" for p in out.data["proposals"]
            )  # filed, not applied


def test_max_mechanical_bounds_a_run_and_the_rest_waits_for_the_next(repo):
    _seed(repo)
    cfgfile = repo / ".ddflow" / "config.toml"
    cfgfile.parent.mkdir(exist_ok=True)
    cfgfile.write_text("[roadmap]\nmax_mechanical = 1\n")
    out = _api(repo, action="run")
    assert out.data["applied_findings"] == 1 and out.data["deferred"] >= 1
    assert _api(repo, action="run").data["applied_findings"] == 1  # the next run takes the next


def test_proposals_are_filed_once_and_recognised_on_the_next_run(repo):
    _seed(repo)
    run_cli(repo, "task", "add", "N1", "--phase", "P", "--title", "no globs one")
    first = _api(repo, action="run").data
    assert first["proposals_filed"]
    second = _api(repo, action="run").data
    assert (
        second["proposals_filed"] == [] and second["proposals_known"] + len(second["dropped"]) >= 1
    )
    listed = _api(repo, action="list").data
    assert listed["open_proposals"] and all(
        p["id"].startswith("RRP-") for p in listed["open_proposals"]
    )
    assert any(r["subject"] == RN.PASS for r in listed["runs"])


# -- applying one proposal needs the operator ---------------------------------------------------

EDGE = {"op": "needs_add", "id": "A", "dep": "K"}


def _file_edge_proposal(repo) -> str:
    from ddflow.api import roadmap_apply as RA

    finding = {"key": C.key_of("overlap", ["A", "K"], EDGE), "kind": "overlap", "ids": ["A", "K"],
               "detail": "A and K edit overlapping files", "evidence": "", "op": EDGE}  # fmt: skip
    filed = RA._file_proposals(repo, [finding], "")
    return filed[0]


def test_a_person_applies_a_proposal_with_yes_and_a_reason_and_it_is_accepted(repo):
    _seed(repo)
    pid = _file_edge_proposal(repo)
    refused = _api(repo, action="apply", id=pid)
    assert refused.exit == 3 and "--yes --reason" in refused.reason
    assert "K" not in _item(repo, "A")["needs"]
    out = _api(repo, action="apply", id=pid, yes=True, reason="operator agreed in review")
    assert out.exit == 0, out.reason
    assert "K" in _item(repo, "A")["needs"]
    assert _state(repo).defs[f"proposal:{pid}"].fields["state"] == "accepted"
    assert _api(repo, action="apply", id=pid, yes=True, reason="again").exit == 3  # no longer open


def test_an_agent_applies_a_proposal_only_with_a_persons_approval(repo):
    from ddflow.api import roadmap as R

    _seed(repo)
    pid = _file_edge_proposal(repo)
    out = R.review(repo, {"action": "apply", "id": pid, "yes": True, "reason": "i say so"}, "bot")
    assert out.exit == 3 and "--approval" in out.reason  # relayed consent is not accepted
    assert "K" not in _item(repo, "A")["needs"]
    ask = re.search(r"approval (Q[0-9a-f]+)", out.reason)
    assert ask, out.reason
    digest = asks_of(_state(repo))[ask.group(1)]["digest"]
    code, _o, err = run_cli(repo, "approvals", "approve", ask.group(1), "--digest", digest[:12])
    assert code == 0, err
    done = R.review(repo, {"action": "apply", "id": pid, "approval": ask.group(1)}, "bot")
    assert done.exit == 0, done.reason
    assert "K" in _item(repo, "A")["needs"]
    # the approval was for that proposal: it cannot be spent on another change
    other = _file_other(repo)
    spent = R.review(repo, {"action": "apply", "id": other, "approval": ask.group(1)}, "bot")
    assert spent.exit == 3 and "K" not in _item(repo, "W")["needs"]


def _file_other(repo) -> str:
    from ddflow.api import roadmap_apply as RA

    op = {"op": "needs_add", "id": "W", "dep": "K"}
    finding = {"key": C.key_of("overlap", ["W", "K"], op), "kind": "overlap", "ids": ["W", "K"],
               "detail": "W and K overlap", "evidence": "", "op": op}  # fmt: skip
    return RA._file_proposals(repo, [finding], "")[0]


def test_a_proposal_that_no_longer_applies_is_refused_and_an_applied_one_can_be_rolled_back(repo):
    _seed(repo)
    pid = _file_edge_proposal(repo)
    run_cli(repo, "update", "A", "--add-needs", "K")  # someone already did it
    out = _api(repo, action="apply", id=pid, yes=True, reason="ok")
    assert out.exit == 3 and "no longer applies" in out.reason
    run_cli(repo, "update", "A", "--remove-needs", "K")
    done = _api(repo, action="apply", id=pid, yes=True, reason="ok")
    assert done.exit == 0
    run = re.search(r"rv-[0-9a-z-]+", done.reason).group(0)
    assert _api(repo, action="rollback", id=run).exit == 0
    assert "K" not in _item(repo, "A")["needs"]


def test_a_proposal_without_a_change_cannot_be_applied(repo):
    from ddflow.api import roadmap_apply as RA

    _seed(repo)
    finding = {"key": C.key_of("no_globs", ["A"], None), "kind": "no_globs", "ids": ["A"],
               "detail": "A has no globs", "evidence": "", "op": None}  # fmt: skip
    pid = RA._file_proposals(repo, [finding], "")[0]
    out = _api(repo, action="apply", id=pid, yes=True, reason="ok")
    assert out.exit == 3 and "no change" in out.reason
    assert _api(repo, action="apply", id="nope", yes=True, reason="ok").exit == 3


# -- the surface --------------------------------------------------------------------------------


def test_the_cli_runs_lists_and_rolls_back(repo):
    _seed(repo)
    code, out, err = run_cli(repo, "--json", "roadmap", "review", "run")
    assert code == 0, err
    run = json.loads(out)["run"]
    code, text, err = run_cli(repo, "roadmap", "review", "list")
    assert code == 0 and run in text, (text, err)
    code, text, err = run_cli(repo, "roadmap", "review", "rollback", run, "--dry-run")
    assert code == 0 and "would restore" in text, (text, err)
    code, text, err = run_cli(repo, "roadmap", "review", "rollback", run)
    assert code == 0 and "rolled back" in text, (text, err)


def test_the_new_knobs_are_declared_and_the_allow_list_copy_still_matches():
    from ddflow.config import Config
    from ddflow.config_sections import roadmap as RC

    cfg = Config.load()
    assert cfg.roadmap.mode == "apply-safe" and cfg.roadmap.max_mechanical == 200
    assert RC.MECHANICAL_CLASSES == C.MECHANICAL


def test_an_agent_reaches_every_operation_through_the_view_family_with_its_approval(
    repo, monkeypatch
):
    """No tool and no property of its own: `ddflow_view action=roadmap op=<verb>` carries the
    proposal id and the family's existing `approval` argument to the operation."""
    from ddflow.api import roadmap_apply as RA
    from ddflow.core import outcome as O
    from ddflow.surfaces import mcp

    seen: dict[str, Any] = {}

    def spy(_repo, args, _agent=""):
        seen.update(args)
        return O.nothing("roadmap.review", "spy", action="apply")

    monkeypatch.setattr(RA, "apply_proposal", spy)
    run_cli(repo, "init")
    reply = mcp.Server(repo, called_from=repo).handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "ddflow_view",
            "arguments": {"action": "roadmap", "op": "apply", "id": "RRP-x", "approval": "Q123"},
        }}
    )  # fmt: skip
    assert "spy" in json.dumps(reply), reply
    assert seen["id"] == "RRP-x" and seen["approval"] == "Q123" and seen["action"] == "apply"


# -- what the reviews found (RR-apply rounds 1 and 2) ----------------------------------------------


def test_chains_of_duplicates_take_one_link_per_run_and_never_leave_a_dangling_need():
    snap = queue(item("A"), item("B"), item("C"), item("D", needs=["C"]))
    plan = AP.plan_ops([dup("C", "A"), dup("A", "B")], snap)
    assert plan.abandon == {"C": "duplicate of A"} and [e["id"] for e in plan.entries] == ["D"]
    assert plan.entries[0]["needs"] == ["A"]  # A stands: the second link waits for the next run
    assert "survivor" in plan.skipped[0]["why"]
    plan = AP.plan_ops([dup("A", "B"), dup("C", "A")], snap)
    assert "abandoned as a duplicate" in plan.skipped[0]["why"]  # a survivor already gone


def test_an_abandon_that_would_strand_its_dependents_is_not_planned():
    snap = queue(item("A"), item("U", needs=["A"]))
    plan = AP.plan_ops([fnd("stale", ["A"], {"op": "abandon", "id": "A"})], snap)
    assert plan.empty and "re-point them first" in plan.skipped[0]["why"]
    free = queue(item("A"))
    assert AP.plan_ops([fnd("stale", ["A"], {"op": "abandon", "id": "A"})], free).abandon


def test_a_dry_run_reports_only_the_proposals_a_real_run_would_file_and_offers_no_undo(repo):
    _seed(repo)
    run_cli(repo, "task", "add", "N1", "--phase", "P", "--title", "no globs one")
    _api(repo, action="run")
    plan = _api(repo, action="plan")
    assert plan.data["dry_run"] and plan.data["proposals"] == []  # all already open
    code, text, err = run_cli(repo, "roadmap", "review", "plan")
    assert code == 0 and "undo with" not in text, (text, err)


def test_two_runs_over_an_unchanged_queue_get_two_run_ids(repo):
    _seed(repo)
    first = _api(repo, action="run").data["run"]
    second = _api(repo, action="run").data["run"]
    assert first != second


def test_a_proposal_whose_recorded_change_was_edited_into_bad_json_is_refused_not_a_crash(repo):
    from ddflow.api import defs as DEFS

    _seed(repo)
    pid = _file_edge_proposal(repo)
    body = _state(repo).defs[f"proposal:{pid}"].fields["body"]
    DEFS.def_update(repo, "proposal", pid, {"body": body.replace('"op": "needs_add"', '"op": ')})
    out = _api(repo, action="apply", id=pid, yes=True, reason="ok")
    assert out.exit == 3 and "not valid JSON" in out.reason


def test_the_batch_runs_its_alongside_hook_on_a_dry_run_too_and_appends_nothing(repo):
    from ddflow.api import batch as B

    _seed(repo)
    calls = []

    def extra(_st, _result):
        calls.append(1)
        raise ValueError("refused by the hook")

    with pytest.raises(ValueError, match="refused by the hook"):
        B.apply(repo, [{"id": "A", "tags": ["x"]}], dry_run=True, alongside=extra)
    assert calls and _item(repo, "A")["tags"] == []


def test_a_log_torn_after_the_audit_leaves_a_run_that_rollback_refuses_not_a_change_without_audit(
    repo, monkeypatch
):
    from ddflow.infra.log import EventLog as EL

    _seed(repo)
    real = EL.append
    state = {"audited": False}

    def torn(self, kind, subject, data=None, *a, **kw):
        if kind.endswith(".updated") and state["audited"]:
            raise OSError("disk full")  # the log tears after the audit event
        if kind == "cadence.ran" and subject == RN.APPLY:
            state["audited"] = True
        return real(self, kind, subject, data, *a, **kw)

    monkeypatch.setattr(EL, "append", torn)
    with pytest.raises(OSError):
        _api(repo, action="run")
    monkeypatch.setattr(EL, "append", real)
    (rec,) = [r for r in RN.runs(_state(repo)) if r["subject"] == RN.APPLY]
    assert _item(repo, "A")["needs"] == ["D"]  # the change was not made
    out = _api(repo, action="rollback", id=rec["run"])
    assert out.exit == 3 and "changed since" in out.reason  # refused, nothing half-restored
