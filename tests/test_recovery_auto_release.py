"""`recover --apply` auto-releases a stalled expired lease whose tree is CLEAN of
uncommitted files, and the `[health]` default auto-recovers stalled and crashed lanes
(B4e7c440b3d).

The shipped default PARKS two crash leftovers that the operator's rule says must be
AUTO-RECOVERED, never parked:

* an `expired_lease` item with 0 dirty files and N unmerged commits: the lease is dead
  and the branch keeps the commits, so releasing it (recording `lease.expired`) loses
  nothing -- the item re-enters the ready/resume set. Today `recover --apply` (and the
  recovery plan) parks it behind "!! ... NOT touched automatically" instead.
* `[health].mode` defaults to `propose` (report-only) and `mode_stalled`/`mode_crashed`
  inherit it, so a stalled or crashed lane's lease is named but never auto-expired.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

from conftest import run_cli

from ddflow.core import recovery_plan as RP
from ddflow.infra.log import EventLog


def test_zero_dirty_expired_lease_is_auto_released_in_the_plan():
    """An `expired_lease` with 0 dirty files and unmerged commits is SAFE_AUTO expire:
    the branch keeps the commits, so only the claim is freed. Never a PROPOSE resume."""
    row = {
        "item": "T1",
        "kind": "expired_lease",
        "worktree": "/wt/T1",
        "holder": "a",
        "salvageable": True,
        "unmerged_commits": 3,
        "dirty_files": 0,
    }
    (a,) = RP.triage(RP.Facts(recoveries=[row]), now=1000.0, limits=RP.Limits())
    assert a.cls == RP.SAFE_AUTO, a
    assert a.evidence["effect"] == "expire"


def test_a_dirty_expired_lease_is_still_parked_for_salvage():
    """The "!!" refuse stays for genuinely salvageable trees: dirty (uncommitted) files."""
    row = {
        "item": "T1",
        "kind": "expired_lease",
        "worktree": "/wt/T1",
        "holder": "a",
        "salvageable": True,
        "unmerged_commits": 0,
        "dirty_files": 2,
    }
    (a,) = RP.triage(RP.Facts(recoveries=[row]), now=1000.0, limits=RP.Limits())
    assert a.cls == RP.PROPOSE
    assert a.evidence["effect"] == "resume"


def test_an_orphan_worktree_with_committed_work_is_reoffered_resume():
    """An orphan worktree whose branch carries unmerged commits (0 dirty files) is a
    RESUME, never parked with a "salvage"/session note (B4e7c440b3d requirement 2)."""
    row = {
        "item": "T2",
        "kind": "orphan_worktree",
        "worktree": "/wt/T2",
        "holder": "(none)",
        "salvageable": True,
        "unmerged_commits": 2,
        "dirty_files": 0,
    }
    (a,) = RP.triage(RP.Facts(recoveries=[row]), now=1000.0, limits=RP.Limits())
    assert a.cls == RP.PROPOSE
    assert a.evidence["effect"] == "resume"
    assert "ddflow claim T2" in a.command


def test_an_adopted_expired_lease_is_not_auto_released_but_resumed():
    """An adopted tree is the harness's own working directory, never ddflow's: an expired
    lease on one is parked (resume), never auto-released (the "leave it to the harness"
    principle)."""
    row = {
        "item": "T1",
        "kind": "expired_lease",
        "worktree": "/wt/T1",
        "holder": "a",
        "salvageable": True,
        "unmerged_commits": 2,
        "dirty_files": 0,
        "adopted": True,
    }
    (a,) = RP.triage(RP.Facts(recoveries=[row]), now=1000.0, limits=RP.Limits())
    assert a.cls == RP.PROPOSE
    assert a.evidence["effect"] == "resume"


def test_health_default_auto_recovers_stalled_and_crashed():
    from ddflow.config import Config
    from ddflow.core import health as H
    from ddflow.services import healthwatch as HW

    modes = HW.modes(Config())
    assert modes[H.STALLED] == "apply"
    assert modes[H.CRASHED] == "apply"


def test_recover_apply_releases_a_zero_dirty_expired_lease_end_to_end(repo: Path):
    """`ddflow recover --apply` releases a stalled expired lease whose tree has only an
    unmerged COMMIT (0 dirty files) and the branch keeps the commit: ready for resume."""
    import re

    from ddflow.api import lifecycle as LC
    from ddflow.core.model import fold

    run_cli(repo, "init")
    cfg = repo / ".ddflow" / "config.toml"
    text = re.sub(r"(?m)^(ttl_s|grace_s) = .*\n", "", cfg.read_text())
    cfg.write_text(text.replace("[lease]\n", "[lease]\nttl_s = 1\ngrace_s = 0\n", 1))

    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    log.append("task.added", "T1", {"parent": "P1", "title": "t", "globs": ["src/*"]})
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "setup"], check=True)

    out = LC.claim(repo, "T1", agent="crashed")
    assert out.exit == 0, out.reason
    wt = Path(out.data["worktree"])
    (wt / "work.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(wt), "add", "work.py"], check=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-qm", "the wanted work"], check=True)
    time.sleep(2.2)  # the lease lapses; the tree is clean and holds one unmerged commit

    code, out_s, err = run_cli(repo, "recover", "--apply", "--owners", "any")
    assert code == 0, (code, out_s, err)

    st = fold(EventLog(repo, "r").read_all())
    lease = st.items["T1"].lease
    assert lease is not None and lease.expired_at  # released: ready for resume
    code, _o, err = run_cli(repo, "claim", "T1", agent="crashed")
    assert code == 0, err  # the released item is re-claimed by its own plain claim (ready)
    head = subprocess.run(
        ["git", "-C", str(repo), "log", "--format=%s", f"main..{out.data['branch']}"],
        capture_output=True,
        text=True,
    ).stdout
    assert "the wanted work" in head  # the branch keeps the commit
