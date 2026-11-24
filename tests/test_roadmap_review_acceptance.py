"""Acceptance of the periodic roadmap review (RR-acceptance, D-roadmap-review-modes).

One fixture queue (`tests/fixtures/roadmap_review/queue.json`) seeds every case the operator's
decision names: a stale need, an out-of-date wave tag, an exact duplicate, a moved glob, a claimed
item and one with an unmerged branch (never touched), an overlap pair (a proposal, never applied) and
a contradiction. A reviewer's findings file (`agent_findings.json`) adds the bad ones the check must
refuse: a missing edge, a cycle across two findings, a fix task made to wait for a feature, a
'do not abandon' stale case, an abandon of someone's work, a claim of mechanical, an unknown id.

The pass proposes; the check refuses the bad; apply performs ONLY the allowed classes; the write set
outside them is proposal records; rollback restores the fixture exactly; the cadence is due after 7
and 21 days."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import roadmap as R
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as APV
from ddflow.services import cadence as CA
from ddflow.services.roadmap_review import runs as RN
from ddflow.services.roadmap_review import snapshot as S

FIX = Path(__file__).parent / "fixtures" / "roadmap_review"
DAY = 86400.0


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *APV.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


def _state(repo):
    return fold(EventLog(repo, "probe").read_all(), strict=False)


def _fields(repo, *, waves: bool = True) -> dict[str, dict]:
    """Every live item's reviewable fields: what a rollback must restore exactly. ``waves=False``
    leaves the derived `wave:N` tags out (the restamp class legitimately writes them everywhere)."""
    out = {
        i: {k: d[k] for k in ("state", "needs", "globs", "tags", "priority", "claimed")}
        for i, d in S.snapshot(_state(repo)).items()
    }
    if not waves:
        for d in out.values():
            d["tags"] = [t for t in d["tags"] if not t.startswith("wave:")]
    return out


def build(repo) -> dict:
    """The fixture queue, built the way a project builds one: through the CLI and the log."""
    q = json.loads((FIX / "queue.json").read_text(encoding="utf-8"))
    run_cli(repo, "init")
    (repo / ".gitignore").write_text(".ddflow/local/\n")
    import subprocess

    for cmd in (["add", "-A"], ["commit", "-qm", "adopt"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True, capture_output=True)
    for p in q["phases"]:
        run_cli(repo, "phase", "add", p["id"], "--title", p["title"])
    for t in q["tasks"]:
        if t.get("after_s"):
            time.sleep(t["after_s"])  # filed later, so the survivor is provably the older
        args = [
            "task",
            "add",
            t["id"],
            "--phase",
            t["phase"],
            "--title",
            t["title"],
            "--globs",
            ",".join(t["globs"]),
        ]
        for flag, key in (("--body", "body"), ("--needs", "needs"), ("--tags", "tags")):
            if t.get(key):
                args += [flag, ",".join(t[key]) if isinstance(t[key], list) else t[key]]
        code, out, err = run_cli(repo, *args)
        assert code == 0, (t["id"], out, err)
        if t.get("complete"):
            EventLog(repo, "x").append("item.completed", t["id"], {"kind": "task"})
        if t.get("claim") or t.get("claim_then_release"):
            code, out, err = run_cli(repo, "claim", t["id"])
            assert code == 0, (t["id"], out, err)
        if t.get("claim_then_release"):
            run_cli(repo, "release", t["id"])
    for d in q["decisions"]:
        code, out, err = run_cli(repo, "decision", "add", "--id", d["id"], "--title", d["title"],
                                 "--decision", d["decision"], "--globs", ",".join(d["globs"]))  # fmt: skip
        assert code == 0, (d["id"], out, err)
    for m in q["moves"]:
        EventLog(repo, "x").append("path.moved", m["old"], m)
    return q


def _api(repo, op, **args):
    return R.review(repo, {"action": op, **args})


# -- the deterministic pass ---------------------------------------------------------------------------


def test_the_lint_finds_each_seeded_class_and_classifies_it(repo):
    build(repo)
    out = _api(repo, "lint")
    assert out.exit == 0, out.reason
    by = {(f["kind"], tuple(f["ids"])): f for f in out.data["findings"]}
    assert by[("stale_needs", ("STALE", "DONE1"))]["class"] == "mechanical"
    assert by[("exact_duplicate", ("DUP2", "DUP1"))]["class"] == "mechanical"
    assert by[("moved_globs", ("MOVED",))]["class"] == "mechanical"
    assert any(k == "wave_restamp" and ids == ("WAVE",) for k, ids in by)
    # somebody's work: reported as skipped, with the reason, never as something to apply
    for iid in ("CLAIMED", "BRANCHED"):
        skipped = by[("stale_needs", (iid, "DONE1"))]
        assert skipped["class"] == "skipped" and "claimed" in skipped["skipped"], iid
    # an overlap is a proposal, whatever its direction
    assert any(f["kind"] == "overlap" and f["class"] == "proposal" for f in out.data["findings"])


def test_plan_changes_nothing_and_run_applies_only_the_allowed_classes(repo):
    build(repo)
    before = _fields(repo)
    before_nowave = _fields(repo, waves=False)
    events = len(EventLog(repo, "probe").read_all())
    plan = _api(repo, "plan")
    assert plan.exit == 0 and plan.data["dry_run"] and plan.data["applied_findings"] >= 4
    assert (
        _fields(repo) == before and len(EventLog(repo, "probe").read_all()) == events
    )  # nothing written

    done = _api(repo, "run")
    assert done.exit == 0, done.reason
    after = _fields(repo)
    after_nowave = _fields(repo, waves=False)
    assert after["STALE"]["needs"] == [] and after["DUP2"]["state"] == "abandoned"
    assert after["DEP"]["needs"] == ["DUP1"]  # the dependent follows the survivor
    assert "wave:9" not in after["WAVE"]["tags"]  # restamped
    st = _state(repo)
    assert st.items["MOVED"].globs == ["new/moved.py"]
    # never somebody's work
    for iid in ("CLAIMED", "BRANCHED"):
        assert after[iid] == before[iid], iid  # not even a wave tag
    # the overlap pair and everything else the pass could only PROPOSE is as it was, wave tags aside
    for iid in ("OVER1", "OVER2", "FEAT", "FIX", "CYC1", "CYC2", "KEEP", "DONE1", "DUP1"):
        assert after_nowave[iid] == before_nowave[iid], iid


def test_everything_the_run_writes_outside_the_allowed_classes_is_a_proposal_record(repo):
    build(repo)
    log = EventLog(repo, "probe")
    seen = len(log.read_all())
    run = _api(repo, "run")
    assert run.exit == 0
    written = log.read_all()[seen:]
    allowed_items = {"STALE", "DUP2", "DEP", "WAVE", "MOVED"}
    fixture = json.loads((FIX / "queue.json").read_text(encoding="utf-8"))
    fixture_tags = {
        t["id"]: [x for x in t.get("tags", []) if not x.startswith("wave:")]
        for t in fixture["tasks"]
    }
    for ev in written:
        if ev.kind in ("task.updated", "item.abandoned", "phase.updated"):
            if ev.subject in allowed_items:
                continue
            # any other item may only have its derived wave tag restamped (the wave_restamp class)
            assert ev.kind == "task.updated" and set(ev.data) == {"tags"}, (ev.kind, ev.subject)
            kept = [t for t in ev.data["tags"] if not t.startswith("wave:")]
            assert kept == fixture_tags.get(ev.subject, []), (
                ev.subject,
                ev.data,
            )  # only wave moved
        elif ev.kind == "def.recorded":
            assert ev.subject.startswith("proposal:RRP-"), ev.subject  # a proposal record
        else:
            assert ev.kind == "cadence.ran", f"unexpected write {ev.kind} on {ev.subject}"
    assert run.data["proposals_filed"], "the overlap and the rest must be filed as proposals"


def test_rollback_restores_the_fixture_exactly_and_is_refused_after_a_change(repo):
    build(repo)
    before = _fields(repo)
    run = _api(repo, "run").data["run"]
    assert _fields(repo) != before
    back = _api(repo, "rollback", id=run)
    assert back.exit == 0, back.reason
    assert _fields(repo) == before  # every field of every item, the abandoned duplicate reopened
    assert _state(repo).items["MOVED"].globs == ["old/moved.py"]

    again = _api(repo, "run").data["run"]
    run_cli(repo, "update", "STALE", "--add-tags", "touched-by-someone")
    refused = _api(repo, "rollback", id=again)
    assert refused.exit == 3 and "STALE" in refused.reason


# -- the agent review's findings ----------------------------------------------------------------------


def test_the_check_refuses_each_bad_finding_by_name_and_keeps_the_rest(repo):
    build(repo)
    path = FIX / "agent_findings.json"
    code, out, err = run_cli(repo, "--json", "roadmap", "review", "check", str(path))
    assert code == 1, err  # a file with bad findings is not clean
    d = json.loads(out)
    codes = sorted(p["code"] for p in d["problems"])
    # exactly these, each by name: the cycle at the edge that closes it, a fix task waiting for a
    # feature, an abandon whose own reason says not to, an abandon of somebody's work, an unknown id,
    # and a claim of a class that is not on the allow-list (kept as a proposal, never applied)
    assert codes == sorted(
        ["cycle", "fix_to_feature", "do_not_abandon", "claimed", "unknown_id", "not_mechanical"]
    )
    assert d["downgraded"][0]["class"] == "proposal"
    kinds = {f["kind"] for f in d["accepted"]}
    assert {"missing_need", "contradiction", "overlap"} <= kinds  # the good ones go on
    assert not {"fix_waits_for_feature", "ghost"} & kinds
    # the cycle is reported at the edge that closes it; the one before it stays valid
    assert "cycle_a" in kinds and "cycle_b" not in kinds


def test_collect_files_the_good_findings_as_proposals_and_applies_nothing(repo):
    build(repo)
    before = _fields(repo)
    prep = _api(repo, "prepare", id="acc1")
    root = Path(prep.data["dir"])
    first = json.loads((root / "manifest.json").read_text())["domains"][0]
    (root / first["findings"]).write_text((FIX / "agent_findings.json").read_text())
    got = _api(repo, "collect", id="acc1", yes=True)
    assert got.exit == 0, got.reason
    filed = got.data["proposals_filed"]
    assert filed and all(p.startswith("RRP-") for p in filed)
    kinds = {p["kind"] for p in got.data["proposals"]}
    assert {"missing_need", "contradiction", "overlap"} <= kinds
    assert "stale_needs" in kinds  # a reviewer's claim of a mechanical class is kept as a PROPOSAL
    assert not {"fix_waits_for_feature", "ghost", "obsolete"} & kinds  # refused by the check
    assert _fields(repo) == before  # an agent review changes nothing in the queue
    # the contradiction is a record for the operator, with no change attached
    body = next(
        r.fields["body"]
        for r in _state(repo).defs.values()
        if r.id in filed and "D-fast" in r.fields["body"]
    )
    assert "Change:" not in body


def test_an_approved_proposal_applies_and_only_then(repo):
    build(repo)
    prep = _api(repo, "prepare", id="acc2")
    root = Path(prep.data["dir"])
    first = json.loads((root / "manifest.json").read_text())["domains"][0]
    (root / first["findings"]).write_text((FIX / "agent_findings.json").read_text())
    filed = _api(repo, "collect", id="acc2", yes=True).data["proposals_filed"]
    edge = next(
        p
        for p in filed
        if "DEP uses the moved module" in _state(repo).defs[f"proposal:{p}"].fields["body"]
    )
    assert "MOVED" not in _state(repo).items["DEP"].needs
    refused = _api(repo, "apply", id=edge)
    assert refused.exit == 3 and "--yes --reason" in refused.reason  # waits for the operator
    done = _api(repo, "apply", id=edge, yes=True, reason="operator agreed")
    assert done.exit == 0, done.reason
    assert "MOVED" in _state(repo).items["DEP"].needs


# -- the cadence --------------------------------------------------------------------------------------


def _due(repo, now: float) -> set[str]:
    """The cadence rows due at ``now`` (epoch seconds), read from the log like `ddflow cadence`."""
    from ddflow.api import operations as OP
    from ddflow.config import Config

    cfg = Config.load(repo)
    ctx = CA.DueContext(repo, cfg, _state(repo), OP.schedule_calendar(cfg), now)
    return {r["cadence"] for r in CA.due_all(ctx)}


def test_the_deterministic_pass_is_due_after_seven_days_and_the_full_review_after_twenty_one(repo):
    build(repo)
    t0 = time.time()
    # never run: each waits for its first run (first known + its offset into its first interval,
    # D-first-run-spread-2026-11-24), none later than one interval
    assert not {"roadmap_review", "roadmap_full_review"} & _due(repo, t0 - 3600)
    assert "roadmap_review" in _due(repo, t0 + 8 * DAY)
    assert "roadmap_full_review" in _due(repo, t0 + 22 * DAY)
    _api(repo, "run")
    EventLog(repo, "x").append("cadence.ran", RN.FULL, {"result": "r", "evidence": {"run": "r1"}})
    ran = time.time()
    assert "roadmap_review" not in _due(repo, ran + 6.9 * DAY)
    assert "roadmap_review" in _due(repo, ran + 7.1 * DAY)
    assert "roadmap_full_review" not in _due(repo, ran + 20.9 * DAY)
    assert "roadmap_full_review" in _due(repo, ran + 21.1 * DAY)
