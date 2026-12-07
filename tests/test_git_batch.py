"""PS-git-batch (R-scalability): `status` with many stale leases spawns a bounded number of
git processes, and `brief` leaves the finished-worktree sweep to its cadence.

Before: the recovery scan measured every expired lease with its own `git status`, `rev-list`,
`merge-base` and `symbolic-ref` calls (622 subprocesses for 126 leases). After: one
`worktree list`, one `for-each-ref` and a per-HEAD cache keep it flat in the lease count.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import lifecycle as LC
from ddflow.api import reporting as RP
from ddflow.infra import git as G
from ddflow.infra.gitbatch import RepoFacts
from ddflow.infra.log import EventLog

STALE = 126
#: The falsifier (PS-git-batch): more than this many subprocesses for `status` fails.
MAX_SPAWNS = 30


def _git(repo: Path, *a: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True)
    return r.stdout.strip()


def _seed_stale(repo: Path, n: int = STALE) -> None:
    """``n`` merged items whose lease lapsed and whose clean tree is still on disk -- the
    shape of the measured log (622 subprocesses for 126 of them)."""
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "Phase one"})
    for i in range(n):
        t = f"T{i}"
        wt = repo.parent / "wts" / t
        _git(repo, "commit", "-q", "--allow-empty", "-m", f"{t} work")
        sha = _git(repo, "rev-parse", "HEAD")
        _git(repo, "worktree", "add", "-q", "-b", f"ddflow/{t}", str(wt), sha)
        log.append("task.added", t, {"parent": "P1", "title": t, "globs": [f"src/{t}.py"]})
        log.append("item.started", t, {})
        lease = {
            "holder": f"agent{i}",
            "at": 1000.0,
            "ttl_s": 60,
            "worktree": str(wt),
            "branch": f"ddflow/{t}",
            "globs": [f"src/{t}.py"],
        }
        log.append("lease.acquired", t, lease)
        log.append("worktree.merged", t, {"branch": f"ddflow/{t}", "sha": sha})
        log.append("gate.passed", t, {"gate": "merge", "by": "x", "evidence": {"sha": sha}})


class _Spawns:
    def __init__(self, monkeypatch):
        self.argv: list = []
        popen = subprocess.Popen  # `subprocess.run` starts a Popen: count each start once
        outer = self

        class CountingPopen(popen):
            def __init__(self, *a, **k):
                outer.argv.append(a[0] if a else k.get("args"))
                super().__init__(*a, **k)

        monkeypatch.setattr(subprocess, "Popen", CountingPopen)


_OID = re.compile(r"\b[0-9a-f]{40}(?:[0-9a-f]{24})?\b")


def _command_form(argv) -> str:
    """One subprocess as a command form: the ``-C <repo>`` prefix and any commit object id
    (random per fixture) are dropped or masked, so the form is stable across fixtures."""
    a = [str(x) for x in argv]
    if len(a) > 2 and a[1] == "-C":
        a = [a[0], *a[3:]]
    return _OID.sub("<oid>", shlex.join(a))


def spawn_signature(argv_list) -> str:
    """The primary diagnostic: the count and the sorted command forms with their counts.
    It changes when a real extra subprocess appears, not when object ids differ."""
    forms: dict[str, int] = {}
    for a in argv_list:
        f = _command_form(a)
        forms[f] = forms.get(f, 0) + 1
    return f"{len(argv_list)} subprocesses: " + "; ".join(
        f"{n}x {f}" for f, n in sorted(forms.items())
    )


def test_spawn_signature_ignores_object_ids_but_not_real_differences():
    def fixture(oid: str, extra: bool = False):
        a = [["git", "-C", "/r/" + oid[:8], "merge-base", oid, "main"] for _ in range(2)]
        a.append(["git", "-C", "/r/x", "rev-parse", "HEAD"])
        if extra:
            a.append(["git", "-C", "/r/x", "symbolic-ref", "HEAD"])
        return a

    one, two = fixture("a" * 40), fixture("b1c2d3e4" * 5)
    assert spawn_signature(one) == spawn_signature(two)
    assert spawn_signature(one) != spawn_signature(fixture("a" * 40, extra=True))
    assert "a" * 40 not in spawn_signature(one)
    # argument boundaries are part of the command form
    assert spawn_signature([["git", "log", "a b"]]) != spawn_signature([["git", "log", "a", "b"]])
    # a short hex-looking argument is a command difference, not an object id
    assert spawn_signature([["git", "x", "deadbee"]]) != spawn_signature([["git", "x", "cafebab"]])


def test_status_with_126_stale_leases_spawns_few_processes(repo, monkeypatch):
    _seed_stale(repo)
    spawns = _Spawns(monkeypatch)
    out = RP.status(repo, agent="reader")
    assert out.exit == 0, out.reason
    assert len(spawns.argv) <= MAX_SPAWNS, f"{STALE} stale leases: {spawn_signature(spawns.argv)}"


def test_brief_sweeps_finished_worktrees_at_most_once_per_interval(repo, monkeypatch):
    run_cli(repo, "init")
    run_cli(repo, "config", "--set", "worktree.sweep_interval_s", "900")
    calls: list = []
    from ddflow.services import cleanup as CL

    monkeypatch.setattr(CL, "sweep_finished", lambda *a, **k: calls.append(1) or [])
    assert LC.brief(repo, agent="reader").exit == 0
    assert LC.brief(repo, agent="reader").exit == 0
    assert len(calls) == 1, "the second brief inside the interval must not sweep again"


def test_sweep_interval_zero_sweeps_on_every_brief(repo, monkeypatch):
    run_cli(repo, "init")
    run_cli(repo, "config", "--set", "worktree.sweep_interval_s", "0")
    calls: list = []
    from ddflow.services import cleanup as CL

    monkeypatch.setattr(CL, "sweep_finished", lambda *a, **k: calls.append(1) or [])
    assert LC.brief(repo, agent="reader").exit == 0
    assert LC.brief(repo, agent="reader").exit == 0
    assert len(calls) == 2


def test_b0c66ec5879_brief_stays_offline_for_remote_main_evidence(repo, monkeypatch):
    run_cli(repo, "init")
    from ddflow.services import mainwatch as MW

    def forbidden_remote(*_args, **_kwargs):
        raise AssertionError("brief must not fetch live remote evidence")

    monkeypatch.setattr(MW.CI, "remote_result", forbidden_remote, raising=False)
    assert LC.brief(repo, agent="reader").exit == 0


def test_recover_still_measures_every_tree(repo):
    """The cap is for read-only views; `recover` weighs all of them."""
    from ddflow.config import Config
    from ddflow.services import leases as L

    _seed_stale(repo, 20)
    found = L.scan(EventLog(repo, "r"), Config.load(repo), repo)
    assert len(found) == 20
    assert all(r.salvageable is False for r in found), [r.advice for r in found[:2]]
    capped = L.scan(EventLog(repo, "r"), Config.load(repo), repo, view=True)
    assert sum(1 for r in capped if r.salvageable is None) == 20 - 16
    assert all(
        "complete" in r.advice or "past the measurement cap" in r.advice for r in capped
    )  # a tree past the cap is named as unmeasured, and `recover` is the way to measure it


def test_an_unknown_commit_is_not_reported_as_off_the_base(repo):
    """`merge-base --is-ancestor` exits 128 for a commit git does not know: that is
    "could not tell", not "not an ancestor": `on_base` answers None for it (never a definite
    False a caller could read as "off the base", B-B3a93d1823), and it is not remembered."""
    from ddflow.infra.gitbatch import RepoFacts

    f = RepoFacts(repo)
    assert f.on_base("0" * 40, "main") is None
    assert ("0" * 40, "main") not in f._on_base


def test_one_query_tells_merged_commits_from_unmerged_ones(repo):
    """`rev-list --no-walk S... ^base` prints only the listed commits the base lacks, so a
    commit that IS an ancestor of the base is remembered as on it (and is one process)."""
    from ddflow.infra.gitbatch import RepoFacts

    on = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "side")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "side")
    off = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "main moves on")
    f = RepoFacts(repo)
    f.prefetch_on_base([on, off], "main")
    assert f._on_base == {(on, "main"): True, (off, "main"): False}


def test_a_base_branch_with_a_paren_keeps_the_batched_ahead_counts(repo):
    """B-gitbatch-paren-base-loses-batch: `%(ahead-behind:...)` ends its atom at the first
    `)`, so a base branch named e.g. `release)1` made the one `for-each-ref` fail and the
    helper return {} (correct only via a later per-HEAD rev-list fallback). The batched
    answer must still be produced, so resolve the base to a commit first."""
    _git(repo, "checkout", "-q", "-b", "release)1")
    base_tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "ddflow/feat")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "feat")
    feat_tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    aheads = G.branch_tip_aheads(repo, "release)1")
    assert aheads.get(feat_tip) == 1, aheads
    assert aheads.get(base_tip) == 0, aheads


def test_a_sweep_that_raises_is_not_retried_on_every_brief(repo, monkeypatch):
    run_cli(repo, "init")
    run_cli(repo, "config", "--set", "worktree.sweep_interval_s", "900")
    calls: list = []
    from ddflow.services import cleanup as CL

    def boom(*a, **k):
        calls.append(1)
        raise RuntimeError("branch cannot be deleted")

    monkeypatch.setattr(CL, "sweep_finished", boom)
    assert LC.brief(repo, agent="reader").exit == 0
    assert LC.brief(repo, agent="reader").exit == 0
    assert len(calls) == 1


def test_a_stamp_that_cannot_be_written_does_not_stop_the_sweep(repo, monkeypatch):
    run_cli(repo, "init")
    calls: list = []
    from ddflow.infra import fsio
    from ddflow.services import cleanup as CL

    def unwritable(*a, **k):
        raise PermissionError("read-only .ddflow/local")

    monkeypatch.setattr(fsio, "replace_text", unwritable)
    monkeypatch.setattr(CL, "sweep_finished", lambda *a, **k: calls.append(1) or [])
    assert LC.brief(repo, agent="reader").exit == 0
    assert len(calls) == 1, "the sweep still runs; only the stamp is lost"


def test_the_cap_stays_out_of_doctor(repo, monkeypatch):
    """D-git-batch-defaults accepts the cap because only `status` and `brief` change: `doctor`
    reaches `health_lines` with no scan of its own and must get the uncapped one."""
    from ddflow.config import Config
    from ddflow.core.model import fold
    from ddflow.services import leases as L

    run_cli(repo, "init")
    views: list = []
    real = L.scan

    def spy(*a, **k):
        views.append(k.get("view", False))
        return real(*a, **k)

    monkeypatch.setattr(L, "scan", spy)
    log = EventLog(repo, "r")
    RP.health_lines(log, fold(log.read_all(), strict=False), Config.load(repo), repo, [])
    assert views and not any(views), views


def test_real_path_follows_a_symlink_as_realpath_does(tmp_path):
    (tmp_path / "real" / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "real")
    (tmp_path / "chain").symlink_to(tmp_path / "link")
    (tmp_path / "rel").symlink_to("real/sub")
    (tmp_path / "dangling").symlink_to(tmp_path / "gone")
    for name in ("link", "chain", "rel", "link/sub", "chain/sub/..", "dangling", "missing/x"):
        assert G.real_path(tmp_path / name) == os.path.realpath(tmp_path / name), name
    assert G.real_path(tmp_path / "link") == os.path.realpath(tmp_path / "real")


def test_a_symlink_loop_is_a_path_and_never_an_exception(tmp_path):
    """`Path.resolve` raises RuntimeError on a loop on Python 3.11 and 3.12; `realpath` does
    not, and a recovery scan must not die on one tree (PS-git-batch)."""
    (tmp_path / "a").symlink_to(tmp_path / "b")
    (tmp_path / "b").symlink_to(tmp_path / "a")
    assert G.real_path(tmp_path / "a") == os.path.realpath(tmp_path / "a")


def test_a_tree_named_through_a_symlink_or_a_loop_gets_an_honest_head(repo, tmp_path):
    (tmp_path / "alias").symlink_to(repo)
    (tmp_path / "a").symlink_to(tmp_path / "b")
    (tmp_path / "b").symlink_to(tmp_path / "a")
    facts = RepoFacts(repo)
    assert facts.head(tmp_path / "alias") == _git(repo, "rev-parse", "HEAD")
    assert facts.head(tmp_path / "a") == ""
    assert facts.ahead(tmp_path / "a", "main") == -1


def test_main_state_resolves_the_default_branch_once(repo, monkeypatch):
    """`status` calls `mainwatch.current` once; target and bug scope share one resolution."""
    from ddflow.config import Config
    from ddflow.services import mainwatch as MW

    run_cli(repo, "init")
    cfg = Config.load(repo)
    cfg.worktree.base_ref = ""
    calls: list[str] = []
    real = MW.W.default_branch

    def counted(root):
        calls.append(str(root))
        return real(root)

    monkeypatch.setattr(MW.W, "default_branch", counted)
    state = MW.current(
        repo, cfg, __import__("ddflow.core.model", fromlist=["fold"]).fold([], strict=False)
    )
    assert len(calls) == 1
    assert state.branch == real(repo)
