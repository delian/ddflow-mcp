"""ci and unit_tests judge a failure against the base's RECORDED known-red set (GM-baseline-wire).

`gate_baseline.apply` used to ask the base branch's tip, id by id, whether a failing test also
fails there. The tip moves while a gate runs for hours and a branch that has not taken main in
holds an OLDER main, so a failure the branch inherited read as new (B1c1e1c9213) and every lane
needed a person to accept what was red on main all along. Here the comparison reads what
`baseline_store` recorded for the item's actual base instead:

* the base is the commit the gated tree contains: ``unit_tests`` runs the branch as it is, so
  its base is the fork point of the branch and main; ``ci`` runs the branch MERGED with main's
  tip, so its base is that tip. When the fork is behind the tip the branch is stale: a failure
  it does not share with the base names the exact next call (`ddflow sync`, merge main once);
* a failing id the recorded set holds, with the same failure text, is baseline-red and needs no
  person (D-baseline-red); an id outside the set is a new failure and refuses; an id whose text
  differs is run on the base to tell a real new offender from a cut repr (`on_base`);
* a sha with no complete record is judged as before (`on_base`, at the right sha) and ONE
  detached run measures it (`start_measure`, single-flight per sha) so the next gate reads the
  record. The run re-runs every failure alone: one that passes alone failed under load, is
  recorded ``flaky`` and never baseline-red.

``[baseline].source = "off"`` keeps the old comparison with the tip.
"""

from __future__ import annotations

import contextlib
import json
import shlex
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..infra import fsio
from ..infra import worktree as W
from ..infra.tomlcfg import atomic_write
from . import baseline_store as BS
from . import jobs
from .gates import baseline_red as BR

#: What the single-flight marker of a running measurement is called, beside the store entries.
RUNNING = ".running"
#: Seconds a claim with no pid yet counts as a launch in progress.
LAUNCH_S = 120
#: Log of the detached run, and the lock that serialises starting it, in the store directory.
LOG_SUFFIX = ".log"
LOCK_SUFFIX = ".lock"
#: The one lock that serialises starting a measurement of any sha (single flight).
START_LOCK = "measure.lock"
#: At most this many recorded ancestors are looked at per gate (newest file first).
ANCESTOR_SCAN = 64
#: Seconds a caller waits for the start lock before it reports the run as running.
LOCK_WAIT_S = 120.0


def settings(cfg: Any) -> tuple[str, str, int]:
    """``([baseline].source, .measure, .keep)``; a config without the section (a bare test
    double) reads as the old comparison with nothing recorded: ``("off", "off", 0)``."""
    if getattr(cfg, "baseline", None) is None:
        return "off", "off", 0
    return str(cfg.baseline.source), str(cfg.baseline.measure), int(cfg.baseline.keep)


def limits(cfg: Any) -> tuple[int, bool]:
    """``([baseline].max_behind, [baseline].single_flight == "on")``; a bare test double reads
    as ``(0, True)``: exact-sha records only, one run at a time."""
    try:
        return int(cfg.baseline.max_behind), cfg.baseline.single_flight != "off"
    except AttributeError:  # a double that predates the knobs
        return 0, True


def ancestor_record(
    repo: Path, sha: str, command: str, keep: int, max_behind: int
) -> tuple[BS.Baseline, int] | None:
    """``(record, behind)``: the newest COMPLETE record of a strict ancestor of ``sha`` at most
    ``max_behind`` commits back, or None. A record of a commit that is not an ancestor is never
    read; at most `ANCESTOR_SCAN` stored shas are looked at."""
    if max_behind <= 0:
        return None
    best: list[tuple[int, str]] = []
    for cand in BS.stored_shas(repo, command)[:ANCESTOR_SCAN]:
        if cand == sha or not W.git(repo, "merge-base", "--is-ancestor", cand, sha).ok:
            continue
        n = behind(repo, cand, sha)
        if 0 < n <= max_behind:
            best.append((n, cand))
    for n, cand in sorted(best):
        held = BS.load(repo, cand, command, keep_days=keep)
        if held is not None and held.complete:
            return held, n
    return None


def fork_point(tree: Path, tip: str) -> str:
    """The commit of the base ``tree``'s HEAD contains: ``merge-base(tip, HEAD)``, "" when git
    cannot say (no common ancestor, not a repository)."""
    found = W.git(tree, "merge-base", tip, "HEAD")
    return found.out if found.ok and found.out else ""


def behind(repo: Path, fork: str, tip: str) -> int:
    """Commits the tip has that the fork does not (0 when equal or git cannot say)."""
    if not fork or fork == tip:
        return 0
    found = W.git(repo, "rev-list", "--count", f"{fork}..{tip}")
    return int(found.out) if found.ok and found.out.isdigit() else 0


def merged_base(repo: Path, tip: str, tested: str) -> str:
    """The newest commit of the base that the tested tree ``tested`` (a ci run's scratch merge,
    `ci_run.tested_sha`) holds: ``merge-base(tip, tested)``, "" when ``tested`` is empty or git
    cannot say (not a commit here, no common ancestor): the caller then keeps the tip."""
    if not tested:
        return ""
    found = W.git(repo, "merge-base", tip, tested)
    return found.out.strip() if found.ok and found.out.strip() else ""


def base_of(gate: str, repo: Path, tree: Path, base: str, tested: str = "") -> tuple[str, str, int]:
    """``(sha, tip, behind)``: the commit the ``gate`` result is judged against, main's tip and
    how far the branch's fork lags it. ``("", "", 0)`` when ``base`` does not resolve.

    ci is judged at the main commit its run MERGED, which is what ``tested`` (the run's tree)
    holds, not at main's tip when the gate ends: main may have moved during a queue wait of
    hours, and a test it fixed since would read as the branch's new failure (B48c70b6773). A run
    without that fact is judged at the tip."""
    tip = W.rev(repo, base)
    if not tip:
        return "", "", 0
    fork = fork_point(tree, tip)
    lag = behind(repo, fork, tip)
    if gate == "ci":
        sha = merged_base(repo, tip, tested) or tip
        return sha, tip, behind(repo, sha, tip) if sha != tip else lag
    return fork or tip, tip, lag


def judge(held: BS.Baseline, ids: list[str], before: dict[str, str] | None) -> dict[str, Any]:
    """The ``on_base``-shaped answer of ``ids`` read from the recorded set ``held``: ``red``
    only when every id is in it with the failure text recorded for it. ``different`` names the
    ids in the set whose text differs (to be settled on the base); ``base_flaky`` the ids the
    recording saw fail only under load."""
    shown = before or {}
    failing = held.failing
    in_set = [i for i in ids if i in failing]
    different = [i for i in in_set if _differs(shown.get(i, ""), failing[i])]
    same = [i for i in in_set if i not in different]
    return {
        "red": len(same) == len(ids),
        "still_failing": same,
        "different": different,
        "unmeasured": [],
        "uncompared": [i for i in in_set if not shown.get(i) or not failing[i]],
        "base_flaky": [i for i in ids if i not in failing and i in held.flaky],
        "missing": [i for i in ids if i not in failing and i not in held.flaky],
        "recorded": True,
        "recorded_at": held.measured_at,
        "ids": ids,
    }


def _differs(branch: str, recorded: str) -> bool:
    """Does the failure text of the branch differ from the recorded digest? A side with no
    text never claims a new offender (nothing to compare)."""
    return bool(branch and recorded and BS.digest_of(branch) != recorded)


def _settle_missing(
    found: dict[str, Any],
    repo: Path,
    sha: str,
    probe: Any,
    run: Callable[..., tuple],
    ttl_s: int,
    tree: Path,
    before: dict[str, str] | None,
) -> dict[str, Any]:
    """Probe IDs absent from an ancestor (or exact) complete record on the exact SHA.
    An absent record entry is not an answer; it must be measured, or honestly unmeasured."""
    ids = found.get("missing") or []
    if not ids:
        return found
    sub = BR.on_base(repo, sha, probe, ids, run, ttl_s, tree, before)
    still = [*found["still_failing"], *sub.get("still_failing", [])]
    unmeasured = list(sub.get("unmeasured", []))
    different = list(sub.get("different", []))
    total = len(found["ids"])
    out = {
        **found,
        "still_failing": still,
        "different": [*found.get("different", []), *different],
        "unmeasured": [*found.get("unmeasured", []), *unmeasured],
        "uncompared": [*found.get("uncompared", []), *sub.get("uncompared", [])],
        "red": len(still) == total,
    }
    out.pop("missing", None)
    return out


def _settle_different(
    found: dict[str, Any],
    repo: Path,
    sha: str,
    probe: Any,
    run: Callable[..., tuple],
    ttl_s: int,
    tree: Path,
    before: dict[str, str] | None,
) -> dict[str, Any]:
    """Run the ids whose text differs from the record on the base: `on_base` compares the
    texts whole (a repr cut at another place is not a new cause), the record only their digest."""
    ids = found["different"]
    if not ids:
        return found
    sub = BR.on_base(repo, sha, probe, ids, run, ttl_s, tree, before)
    still = [*found["still_failing"], *sub.get("still_failing", [])]
    unmeasured = list(sub.get("unmeasured", []))
    diff = list(sub.get("different", []))
    total = len(found["ids"])
    return {
        **found,
        "still_failing": still,
        "different": diff,
        "unmeasured": [*found.get("unmeasured", []), *unmeasured],
        "uncompared": [*found.get("uncompared", []), *sub.get("uncompared", [])],
        "red": len(still) == total,
    }


def compare(  # noqa: PLR0913, PLR0917 -- the gate's whole question; `apply` carries the same
    repo: Path,
    cfg: Any,
    gate: str,
    base: str,
    probe: Any,
    measure_def: Callable[[], Any],
    ids: list[str],
    run: Callable[..., tuple],
    tree: Path,
    before: dict[str, str] | None,
    tested: str = "",
) -> dict[str, Any]:
    """``on_base``'s answer for ``ids``, from the record of the item's base when there is one.
    ``tested`` is the commit a ci run's checks ran in (`ci_run.tested_sha`), which names the
    main commit the run merged (`base_of`).

    ``measure_def()`` is the gate whose UNSCOPED command measures a whole base (the unit_tests
    gate, None when there is none); the record is kept under its command. Without a record the failing ids are run on
    the base at the right sha and, with ``[baseline].measure = "auto"``, ONE detached run is
    started to record it."""
    ttl_s = int(cfg.gates.baseline_cache_ttl_s)
    source, measure, keep = settings(cfg)
    if source != "recorded":
        return BR.on_base(repo, base, probe, ids, run, ttl_s, tree, before)
    sha, tip, lag = base_of(gate, repo, tree, base, tested)
    if not sha:
        return BR.on_base(repo, base, probe, ids, run, ttl_s, tree, before)
    whole = measure_def()
    command = (whole or probe).command
    max_behind, single = limits(cfg)
    held = BS.load(repo, sha, command, keep_days=keep)
    near = None
    if held is None or not held.complete:
        near = ancestor_record(repo, sha, command, keep, max_behind)
        held = near[0] if near else None
    if held is not None:
        found = judge(held, ids, before)
        found = _settle_different(found, repo, sha, probe, run, ttl_s, tree, before)
        if near is not None:
            found = _settle_missing(found, repo, sha, probe, run, ttl_s, tree, before)
        found["cached"] = True
        if near:  # read from an ancestor: say which and how far behind
            found["baseline_from"] = {"sha": near[0].sha, "behind": near[1]}
    else:
        found = BR.on_base(repo, sha, probe, ids, run, ttl_s, tree, before)
        found["recorded"] = False
        if measure == "auto" and whole is not None:
            late = behind(repo, sha, tip) if max_behind > 0 else 0
            if late > max_behind:  # obsolete before it could finish: never started
                found["measure"] = {"state": "obsolete", "behind": late, "max_behind": max_behind}
            else:
                found["measure"] = start_measure(repo, sha, whole.command, keep, single=single)
    found.update({"base": base, "base_sha": sha})
    if lag and not found.get("red"):
        found["stale"] = {"tip": tip, "behind": lag, "next": "ddflow sync"}
    return found


def from_text(found: dict[str, Any]) -> str:
    """Which ancestor's record judged this gate and how far behind it was, "" for an exact one."""
    src = found.get("baseline_from")
    if not src:
        return ""
    return f"judged by the baseline of ancestor {src['sha'][:8]}, {src['behind']} commit(s) behind"


def stale_text(found: dict[str, Any], base: str) -> str:
    """What to do about a branch that lags ``base`` (the exact next call), "" when it does not."""
    stale = found.get("stale")
    if not stale:
        return ""
    return (
        f"the branch's base is {stale['behind']} commit(s) behind {base} ({stale['tip'][:8]}): "
        f"merge {base} once with `{stale['next']}`, then run this gate again"
    )


# -- the one detached measurement per sha ---------------------------------------------------


def marker(repo: Path, sha: str, command: str) -> Path:
    return BS._path(repo, sha, command).with_suffix(RUNNING)


def _held(path: Path) -> bool:
    """Is the marker a live claim: the run's pid is alive, or no pid is written yet and the claim
    is young (its launch is in progress)?"""
    pid = _marker_pid(path)
    if pid:
        return jobs.alive(pid)
    try:
        return CLOCK.wall() - path.stat().st_mtime < LAUNCH_S
    except OSError:
        return False


def _exclusive(path: Path) -> contextlib.AbstractContextManager[None]:
    """Hold an exclusive lock on ``path`` (made if absent), at most ``LOCK_WAIT_S`` seconds: one
    caller at a time decides whether a run exists and starts it, so two lanes at one sha cannot
    both take over a dead claim."""
    return fsio.file_lock(path, LOCK_WAIT_S)


def _alive_elsewhere(repo: Path, own: Path) -> dict[str, Any] | None:
    """The live claim of any OTHER measurement (another sha or another command), or None; a claim whose run is gone is
    removed here (a stale lock of a dead pid is cleared)."""
    for path in sorted(BS.store_dir(repo).glob(f"*{RUNNING}")):
        if path == own:  # this sha and command: the caller has just looked at it
            continue
        if _held(path):
            return {"state": "running", "pid": _marker_pid(path), "sha": path.name.split(".")[0]}
        path.unlink(missing_ok=True)
    return None


def start_measure(
    repo: Path, sha: str, command: str, keep: int, *, single: bool = True
) -> dict[str, Any]:
    """Start the detached run that records ``sha`` unless a record exists or one is running:
    ``{"state": "recorded" | "running" | "started" | "failed", "pid": int}``. Single-flight per
    sha and command (``keep`` is ``[baseline].keep``: a record older than it is no record): under an flock a marker file is written BEFORE the launch (a claim with no
    pid yet counts as a launch in progress) and then holds the run's pid; a marker whose run is
    gone is replaced. With ``single`` (``[baseline].single_flight``, default) NO other sha's run
    may be alive either: one measurement per project at a time. Best effort: a failure to start costs only the record."""
    if _recorded(repo, sha, command, keep):  # no lock to wait for when it is already there
        return {"state": "recorded"}
    path = marker(repo, sha, command)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fsio.ensure_ignored_dir(path.parent)
        with _exclusive(path.parent / START_LOCK):
            if _recorded(
                repo, sha, command, keep
            ):  # read again under the lock: a run that finished
                return {"state": "recorded"}  # while we waited recorded it
            if path.exists() and _held(path):
                return {"state": "running", "pid": _marker_pid(path), "sha": sha}
            if single and (other := _alive_elsewhere(repo, path)):
                return other
            atomic_write(path, "{}")  # the claim, before the launch
            sys.stderr.write(
                f"[baseline].measure = auto: starting the WHOLE suite on a copy of {sha[:12]} to "
                f"record what fails there: {command}\n"
            )
            try:
                pid = jobs.launch(
                    shlex.join(_argv(repo, sha, command)), Path(repo), path.with_suffix(LOG_SUFFIX)
                )
            except (OSError, RuntimeError):
                path.unlink(missing_ok=True)
                raise
            with contextlib.suppress(
                OSError
            ):  # the run is alive either way: only its pid is unsaid
                atomic_write(path, json.dumps({"pid": pid, "sha": sha}))
    except fsio.LockTimeout:
        return {"state": "running"}  # another caller is starting it
    except (OSError, RuntimeError) as err:
        return {"state": "failed", "why": str(err)[:200]}
    return {"state": "started", "pid": pid}


def _recorded(repo: Path, sha: str, command: str, keep: int) -> bool:
    """Is there a complete record the gates would read (within ``[baseline].keep`` days)?"""
    held = BS.load(repo, sha, command, keep_days=keep)
    return held is not None and held.complete


def _argv(repo: Path, sha: str, command: str) -> list[str]:
    return [sys.executable, "-m", "ddflow.services.baseline_measure", str(repo), sha, command]


def _marker_pid(path: Path) -> int:
    try:
        pid = json.loads(path.read_text(encoding="utf-8")).get("pid")
    except (OSError, ValueError, AttributeError):
        return 0
    return pid if isinstance(pid, int) else 0


def flaky_text(found: dict[str, Any], base: str) -> str:
    """Why a failing id that the record holds as flaky is still a new failure here, or ""."""
    flaky = found.get("base_flaky")
    if not flaky:
        return ""
    return (
        f"{len(flaky)} of them failed on {base} too, but only under the load of its whole suite "
        f"(recorded flaky: they pass alone there): {', '.join(flaky[:5])}"
    )
