"""Apply the SAFE_AUTO half of a recovery plan, and gather the facts it triages
(DX-recovery-plan, orphan-recovery.md research sections 3.2, 3.6 and 3.7).

``core.recovery_plan`` is the pure brain; this module is the hands. It

* gathers the measured rows the triage consumes (the lease sweep's recoveries, the
  orphaned gate-run markers, the unended jobs, the queue entries left running) --
  reusing the very same measures `doctor` and `scan` read, never a second detector;
* applies only SAFE_AUTO actions, each under the recovery flock, re-checking its own
  precondition immediately before acting (time-of-check gap);
* counts recovery attempts per item (today the fold of `lease.expired`, the honest
  predecessor of the `recovery.resumed` fold `DX-recovery-guards` will add);
* reads the kill switch: with `.ddflow/local/recovery.stop` present, an apply refuses
  (exit 3) instead of running -- the plan keeps printing, a dry run changes nothing.

All the I/O in one place; everything irreversible is an event append with a
deterministic key (`L.expire` and `job.ended` already behave that way: folding twice is
a no-op).
"""

from __future__ import annotations

import contextlib
import importlib
import re
from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.digest import content_digest
from ..infra import fsio
from ..infra import worktree as W
from ..services import leases as L
from ..services import mergequeue as MQ

#: Marker file that stops `recover --apply` from running anything (plan stays dry).
KILL_SWITCH = "recovery.stop"

#: The recovery flock, one pass at a time. The kernel frees it with its holder, so a
#: crashed pass never wedges the next one (the merge-queue integrator lock is the model).
LOCK = "recovery.lock"


def local_dir(repo: Path) -> Path:
    return Path(repo) / ".ddflow" / "local"


def kill_switch_path(repo: Path) -> Path:
    return local_dir(repo) / KILL_SWITCH


def kill_switch(repo: Path, cfg=None) -> bool:
    """Is the emergency brake on? Read per pass: the operator can pull it mid-flight.

    D-recovery-one-design names one knob family `[recover]` (enabled kill switch;
    auto = propose|safe), landed with DX-recovery-guards. Until it exists, the brake is
    the marker file; once the section ships, its `enabled` is the one answer and the
    file waits for file-less projects."""
    rc = getattr(cfg, "recover", None)
    if rc is not None and hasattr(rc, "enabled"):
        return not rc.enabled
    return kill_switch_path(repo).exists()


def attempt_counts(log) -> dict[str, int]:
    """item -> how many times its lease lapsed into recovery so far.

    Work began here because falling back into the expire-to-claim loop is the loop the
    cap exists to break; the `recovery.resumed` event lands with DX-recovery-guards and
    this fold moves with it."""
    out: dict[str, int] = {}
    for e in log.read_all():
        if e.kind == "lease.expired":
            out[e.subject] = out.get(e.subject, 0) + 1
    return out


@contextlib.contextmanager
def pass_lock(repo: Path):
    """Hold the recovery flock or yield False (another pass holds it)."""
    d = local_dir(repo)
    d.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(fsio.file_lock(d / LOCK, 0))
        except fsio.LockTimeout:
            yield False
            return
        yield True


def job_rows(st, jobs) -> list[dict]:
    """Unended jobs whose process already made its answer known, as plain rows."""
    out = []
    for j in st.jobs.values():
        if j.ended_at:
            continue
        s = jobs.status(j)
        if s.state in ("exited", "gone"):
            out.append({"id": j.id, "item": j.item, "state": s.state, "exit_code": s.exit_code})
    return out


def apply(repo: Path, log, agent: str, actions, cfg=None) -> list[dict]:
    """Run each SAFE_AUTO action, once, under the flock; PROPOSE/OPERATOR are shown only.

    Returns one row per action: ``applied`` True/False and what was recorded. An action
    whose precondition no longer holds (already expired, job already ended, the queue
    entry moved) is applied=False with its reason, never an error: folding twice is a
    no-op by the doc's design, so re-applying is the expected and safe outcome.

    The kill switch is read again under the flock, immediately before acting: the
    operator can pull the brake after the caller's own pre-check, and the pointer check
    is cheap enough to mean it."""
    rows = []
    with pass_lock(repo) as lock:
        if not lock:
            return [
                {
                    "item": a.item,
                    "applied": False,
                    "note": "another recovery pass holds the flock; nothing ran here",
                }
                for a in actions
            ]
        for i, a in enumerate(actions):
            if kill_switch(repo, cfg):
                # Re-read per action: the operator can pull the brake mid-pass and the
                # remaining SAFE_AUTO must stop. The note says which of the two it was.
                note = (
                    "the kill switch was pulled mid-pass"
                    if i
                    else "the kill switch is on: nothing ran"
                )
                rows += [{"item": x.item, "applied": False, "note": note} for x in actions[i:]]
                break
            try:
                rows.append(_one_safe(repo, log, agent, a, L, MQ, cfg))
            except Exception as e:  # one bad step must not sink the pass
                rows.append({"item": a.item, "applied": False, "note": f"failed: {e!r}"})
    return rows


def fence_actions(repo: Path, st, actions, recoveries) -> None:
    """Bind lease/tree effects to the exact measurements that authorised them.

    ``recoveries`` and ``st`` are the same snapshot the plan was triaged from. The fence is
    data, not a capability: ``apply`` proves every field again under the log's append lock.
    """
    rows = {r.item: r for r in recoveries}
    for action in actions:
        if action.evidence.get("effect") not in ("expire", "abandon_stale_backlog"):
            continue
        rec = rows.get(action.item)
        if rec is None:
            continue
        it = st.items.get(rec.item)
        lease = it.lease if it is not None else None
        action.evidence["fence"] = {
            "lease_event": lease.event if lease is not None else "",
            "holder": lease.holder if lease is not None else "",
            "renewed_at": lease.renewed_at if lease is not None else 0.0,
            "worktree": rec.worktree,
            "adopted": rec.adopted,
            "dirty_files": rec.dirty_files,
            "unmerged_commits": rec.unmerged_commits,
            "behind": rec.behind,
            "code_behind": rec.code_behind,
            "head": rec.head_sha,
            "dirty_digest": rec.dirty_digest,
        }


def _tree_fingerprint(repo: Path, worktree: str) -> str:
    """Git-only identity of every measured tracked/untracked content, never its raw data.

    A binary HEAD diff covers tracked paths, modes, staged and unstaged content. Git's
    read-only blob hashes then cover non-cache untracked/ignored paths. Empty output means
    an unmeasurable tree, never permission to abandon unknown content.
    """
    wt = W.load_path(repo, worktree) if worktree else None
    if wt is None or not wt.exists():
        return ""
    tracked = W.git(wt, "diff", "--binary", "--no-ext-diff", "HEAD", "--", binary=True)
    names = W.git_paths(wt, "ls-files", "--others", "--exclude-standard")
    ignored = W.git_paths(wt, "ls-files", "--others", "--ignored", "--exclude-standard")
    if not tracked.ok or names is None or ignored is None:
        return ""
    names = sorted({name for name in (*names, *ignored) if not W.is_cache(name)})
    hashed = W.git(wt, "hash-object", "--", *names, binary=True) if names else None
    if hashed is not None and (not hashed.ok or len(hashed.out.splitlines()) != len(names)):
        return ""
    paths = b"".join(name.encode("utf-8", "surrogatepass") + b"\0" for name in names)
    material = b"\0paths\n" + paths
    if hashed is not None:
        material += b"\0blobs\n" + hashed.out_bytes
    return content_digest(tracked.out_bytes + material)


def _tree_snapshot(repo: Path, worktree: str, branch: str) -> tuple[str, str]:
    """One measured HEAD/content pair; HEAD movement during the probe means unknown."""
    head = _tree_head(repo, worktree, branch)
    digest = _tree_fingerprint(repo, worktree)
    return (head, digest) if head == _tree_head(repo, worktree, branch) else ("", "")


def _tree_head(repo: Path, worktree: str, branch: str) -> str:
    """The measured tree's HEAD, or its branch tip when the tree is already gone."""
    wt = W.load_path(repo, worktree) if worktree else None
    if wt is not None and wt.exists():
        return W.head_sha(wt)
    if not branch:
        return ""
    answer = W.git(repo, "rev-parse", "--verify", branch)
    return answer.out.strip() if answer.ok else ""


def _config(repo: Path, cfg):
    if cfg is not None:
        return cfg
    return importlib.import_module("ddflow.config").Config.load(repo)


def _lease_fence_problem(log, lease, expected, cfg) -> str:
    """Compare the current claim with the exact claim the recovery scan measured."""
    if expected["lease_event"]:
        if lease is None:
            return "claim changed since the recovery scan: its owner was released"
        identity = (
            lease.event == expected["lease_event"]
            and lease.holder == expected["holder"]
            and lease.renewed_at == expected["renewed_at"]
        )
        if not identity:
            return "claim changed since the recovery scan: the exact lease event differs"
        if lease.live(CLOCK.wall(), cfg.lease.grace_s):
            return "claim is live after renewal or takeover; the stale expiry was not applied"
    elif lease is not None:
        return "claim changed since the recovery scan: another owner took the item"
    if lease is not None and L.foreign(lease, log.clone_id(create=False)):
        return "claim changed or is foreign: its tree cannot be measured safely here"
    return ""


def _tree_fence_problem(repo: Path, rec, a, expected) -> str:
    """Compare a fresh single-tree measurement with the one that authorised the effect."""
    if rec.adopted or expected["adopted"]:
        return "adopted trees are never changed by an automatic recovery pass"
    if rec.salvageable is None:
        return "tree is unmeasurable since the recovery scan; nothing was expired or abandoned"
    for field in ("worktree", "dirty_files", "unmerged_commits"):
        if getattr(rec, field) != expected[field]:
            return f"tree changed since the recovery scan: {field} differs"
    if rec.head_sha != expected["head"]:
        return "tree changed since the recovery scan: HEAD differs"
    fingerprint = rec.dirty_digest
    if not fingerprint and (rec.worktree or expected["dirty_digest"]):
        return "tree is unmeasurable since the recovery scan; its content was not compared"
    if fingerprint != expected["dirty_digest"]:
        return "tree changed since the recovery scan: dirty content or paths differ"
    if a.evidence.get("effect") == "abandon_stale_backlog":
        for field in ("behind", "code_behind"):
            if getattr(rec, field) != expected[field]:
                return f"tree changed since the recovery scan: {field} differs"
    elif rec.dirty_files != 0:
        return "tree changed since the recovery scan: new uncommitted content is present"
    return ""


def _fence_problem(repo: Path, log, a, cfg, *, st=None) -> str:
    """Why the original lease/tree measurement no longer authorises this effect.

    The caller holds ``log.transaction()`` for this check and its effect. A missing fence,
    an unknown owner, a live/renewed/different lease, an adopted/foreign tree, or an
    unmeasurable/changed tree all fail closed. ``None`` is never read as clean.
    """
    expected = a.evidence.get("fence")
    required = {
        "lease_event",
        "holder",
        "renewed_at",
        "worktree",
        "adopted",
        "dirty_files",
        "unmerged_commits",
        "behind",
        "code_behind",
        "head",
        "dirty_digest",
    }
    if not isinstance(expected, dict) or not required <= expected.keys():
        return "stale action has no complete claim/tree fence; rescan instead of expiring"
    st = st if st is not None else L._fold(log)
    it = st.items.get(a.item)
    if it is None:
        return "item changed since the recovery scan: it no longer exists"
    lease = it.lease
    if changed := _lease_fence_problem(log, lease, expected, cfg):
        return changed
    kind = "expired_lease" if lease is not None else "orphan_worktree"
    rec = L.Recovery(
        it.id,
        lease.holder if lease is not None else "(none)",
        kind,
        lease.worktree if lease is not None else it.worktree,
        branch=(lease.branch if lease is not None else it.branch) or it.branch,
        adopted=it.adopted,
    )
    L._measure(rec, repo, cfg)
    return _tree_fence_problem(repo, rec, a, expected)


def _expire(repo: Path, log, a, cfg) -> dict:
    """Expire only the exact expired lease and unchanged tree named by the plan."""
    with log.transaction():
        if changed := _fence_problem(repo, log, a, _config(repo, cfg)):
            return {"item": a.item, "applied": False, "note": changed}
        recorded = L.expire(log, a.item, reason="recovery-plan sweep: clean tree")
    return {
        "item": a.item,
        "applied": bool(recorded),
        "note": a.reason if recorded else "an expiry is already recorded",
    }


def _one_safe(repo, log, agent, a, L, MQ, cfg=None) -> dict:
    """One action under the flock, its own precondition re-checked immediately before it
    acts. PROPOSE/OPERATOR come back shown-only; an unexpected step reports, never sinks."""
    if a.cls != "safe_auto":
        return {"item": a.item, "applied": False, "note": f"{a.cls} is shown only"}
    if a.evidence.get("effect") == "expire":
        return _expire(repo, log, a, cfg)
    if a.evidence.get("effect") == "record_unavailable":
        GA = importlib.import_module("ddflow.api.gates")
        swept = GA.sweep_dead_runs(repo, agent, a.item)
        return {
            "item": a.item,
            "applied": bool(swept),
            "note": f"{a.evidence.get('gate')} unavailable recorded"
            if swept
            else f"{a.evidence.get('gate')}: nothing owed since the run began",
        }
    if a.evidence.get("effect") == "job_end":
        JAPI = importlib.import_module("ddflow.api.jobs")
        out = JAPI.job_end(repo, job=a.evidence.get("job", ""), agent=agent)
        return {"item": a.item, "applied": out.exit == 0, "note": out.reason}
    if a.evidence.get("effect") == "requeue":
        return _requeue(repo, agent, a, MQ)
    if a.evidence.get("effect") == "repair_base_ref":
        return _repair_base_ref(repo, a)
    if a.evidence.get("effect") == "abandon_stale_backlog":
        return _abandon_stale_backlog(repo, log, agent, a, cfg)
    return {
        "item": a.item,
        "applied": False,
        "note": f"unknown effect {a.evidence.get('effect')!r}",
    }


def _repair_base_ref(repo: Path, a) -> dict:
    """Reset a worktree's own `.ddflow/config.toml` `base_ref = "--flag"` to the default
    (``base_ref = ""`` = auto-detect). Targets the single base_ref line and nothing else,
    so it is idempotent and never touches a comment or another section."""
    worktree = a.evidence.get("worktree", "")
    path = (W.load_path(repo, worktree) / ".ddflow" / "config.toml") if worktree else None
    if not path or not path.exists():
        return {
            "item": a.item,
            "applied": False,
            "note": "its worktree has no local config to repair",
        }
    try:
        text = path.read_text("utf-8")
        new, n = re.subn(
            r'^(\s*base_ref\s*=\s*)["\'][^"\']*["\'](\s*(?:#.*)?)$',
            r'\1""\2',
            text,
            count=1,
            flags=re.M,
        )
        if n == 0:
            return {"item": a.item, "applied": False, "note": "no base_ref line to repair"}
        fsio.atomic_write(path, new, encoding="utf-8")
        return {"item": a.item, "applied": True, "note": a.reason}
    except Exception as e:
        return {"item": a.item, "applied": False, "note": f"failed: {e!r}"}


#: Where a salvage patch is written before a stale-backlog abandon (DX-orphan-auto-abandon):
#: the record that dirty uncommitted work was preserved before the tree is disposed.
SALVAGE_DIR = "salvage"


def _salvage_dirty_diff(repo: Path, item: str, wt) -> Path | None:
    """Export ``wt``'s uncommitted tracked changes to ``.ddflow/local/salvage/<id>.dirty.patch``.

    Returns the path written, or None when there was nothing to export (clean tree, gone
    tree, or git could not answer). Nothing written is "nothing to export", never "clean":
    an export that failed is still reported as None, and the abandon still runs -- a tree
    holding uncommitted work is KEPT by the disposal guard that follows, so the failure is
    a missed belt, not lost work.
    """
    if not wt or not wt.exists():
        return None
    r = W.git(wt, "diff", "HEAD", "--binary")
    if not r.ok or not r.out.strip():
        return None
    patch = local_dir(repo) / SALVAGE_DIR / f"{item}.dirty.patch"
    patch.parent.mkdir(parents=True, exist_ok=True)
    fsio.atomic_write(patch, r.out, encoding="utf-8")
    return patch


def _abandon_with_patch(repo: Path, agent: str, a, patch: Path | None) -> dict:
    """Settle an already-exported stale-backlog item through the existing guarded abandon."""
    item = a.item
    LC = importlib.import_module("ddflow.api.lifecycle.complete")
    out = LC.abandon(repo, item, reason="stale-backlog", agent=agent)
    if out.exit != 0:
        return {"item": item, "applied": False, "note": f"abandon refused: {out.reason}"}
    note = "abandoned (stale-backlog)"
    if patch is not None:
        note += f"; dirty diff exported to {patch}"
    return {"item": item, "applied": True, "note": note}


def _abandon_now(repo: Path, agent: str, a) -> dict:
    """Export the dirty diff, then run the existing guarded abandon operation."""
    wt = W.load_path(repo, a.evidence.get("worktree", "")) if a.evidence.get("worktree") else None
    patch = _salvage_dirty_diff(repo, a.item, wt)
    return _abandon_with_patch(repo, agent, a, patch)


def _abandon_stale_backlog(repo: Path, log, agent: str, a, cfg) -> dict:
    """Revalidate the stale measurement, then abandon that same stale-backlog state.

    The append lock spans measurement, one export and settlement. The final measurement is
    immediately adjacent to settlement: there is no second export in between to reopen the
    check/effect gap or silently delete a live peer's newly committed state.
    """
    if "fence" not in a.evidence and a.item not in L._fold(log).items:
        # Preserve the legacy isolated-helper contract for a fake item with no owner/tree
        # record. Real logged work never takes this path: every production plan is fenced.
        return _abandon_now(repo, agent, a)
    with log.transaction():
        snapshot = L._fold(log)
        if changed := _fence_problem(repo, log, a, _config(repo, cfg), st=snapshot):
            return {"item": a.item, "applied": False, "note": changed}
        wt_text = a.evidence.get("worktree", "")
        wt = W.load_path(repo, wt_text) if wt_text else None
        patch = _salvage_dirty_diff(repo, a.item, wt)
        if changed := _fence_problem(repo, log, a, _config(repo, cfg), st=snapshot):
            return {"item": a.item, "applied": False, "note": changed}
        return _abandon_with_patch(repo, agent, a, patch)


def _requeue(repo, agent, a, MQ) -> dict:
    """THIS entry only: a plan action may never requeue an entry the plan did not name
    (the whole-list requeue is the integrator's own standby, not this pass's)."""
    try:
        with MQ.integrator(repo, agent=agent) as integrator:
            taken: list[str] = []
            if integrator:
                for e in MQ.entries(repo):
                    if e.item == a.item and e.state == MQ.RUNNING:
                        e.state, e.started_at = MQ.QUEUED, 0.0
                        e.reason = "the recovery pass requeued it (integrator gone)"
                        MQ._write(repo, e)
                        taken.append(e.item)
        return {
            "item": a.item,
            "applied": bool(taken),
            "note": f"{a.item} requeued"
            if taken
            else f"{a.item} is not a running entry anymore"
            if integrator
            else "the integrator lock is held; the next integrator run takes it",
        }
    except Exception as e:  # one bad step must not sink the pass
        return {"item": a.item, "applied": False, "note": f"failed: {e!r}"}
