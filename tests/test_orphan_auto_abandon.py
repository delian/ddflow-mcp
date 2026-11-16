"""DX-orphan-auto-abandon: recover/cleanup settles the not-worth-recovering orphan class
by policy instead of by agent judgement each time.

The decision is keyed off the split `DriftReport` already computes: `behind` (how many
commits the branch is behind its base) vs `code_behind` (of those, how many touch code
paths outside `[worktree].behind_ignore_globs`). A branch that is N commits behind with
`code_behind == 0` (behind only in event-log movement) and NO merge-ready committed work
is abandoned with `--reason stale-backlog` after its dirty diff is exported to
`.ddflow/local/salvage/<id>.dirty.patch`. Merge-ready committed work is NEVER abandoned.
"""

from __future__ import annotations

import json
import subprocess

from conftest import run_cli

from ddflow.core import outcome as O
from ddflow.core import recovery_plan as RP


def _row(
    item="T1",
    kind="orphan_worktree",
    salvageable=False,
    behind=100,
    code_behind=0,
    unmerged=0,
    dirty=0,
):
    """One measured recovery row, the shape `plain(Recovery)` surfaces to the triage."""
    return {
        "item": item,
        "kind": kind,
        "worktree": f"/wt/{item}",
        "holder": "(none)",
        "salvageable": salvageable,
        "behind": behind,
        "code_behind": code_behind,
        "unmerged_commits": unmerged,
        "dirty_files": dirty,
    }


def _one(rows, **kw) -> list[RP.Action]:
    facts = RP.Facts(recoveries=rows, attempts=kw.pop("attempts", {}))
    return RP.triage(facts, now=1000.0, limits=RP.Limits(**kw))


def _effect(a: RP.Action) -> str:
    return a.evidence.get("effect")


class TestStaleBacklogTriage:
    def test_behind_only_in_events_with_no_merge_work_is_abandoned(self):
        (a,) = _one([_row(behind=100, code_behind=0, unmerged=0)], abandon_stale_behind=0)
        assert a.cls == RP.SAFE_AUTO
        assert a.evidence["effect"] == "abandon_stale_backlog"
        assert "ddflow abandon T1 --reason stale-backlog" in a.command
        assert a.evidence["behind"] == 100

    def test_a_dirty_but_unmerged_free_stale_tree_is_abandoned(self):
        """Uncommitted (dirty) files do not rescue a stale-backlog tree: the dirty diff is
        exported by the apply half, then the item is abandoned."""
        (a,) = _one([_row(behind=50, code_behind=0, unmerged=0, dirty=1)], abandon_stale_behind=0)
        assert a.evidence["effect"] == "abandon_stale_backlog"
        assert a.cls == RP.SAFE_AUTO

    def test_merge_ready_committed_work_is_never_abandoned(self):
        """A branch with commits ahead (unmerged) may hold work ready to merge."""
        (a,) = _one(
            [_row(behind=100, code_behind=0, unmerged=3, salvageable=True)], abandon_stale_behind=0
        )
        assert _effect(a) != "abandon_stale_backlog"
        assert _effect(a) == "resume"

    def test_code_behind_positive_is_never_abandoned(self):
        """behind in CODE (a commit touching a real path is missing) is not stale-backlog."""
        (a,) = _one([_row(behind=100, code_behind=5, unmerged=0)], abandon_stale_behind=0)
        assert _effect(a) != "abandon_stale_backlog"

    def test_not_behind_is_never_abandoned(self):
        """behind not past the threshold stays the ordinary clean-orphan proposal."""
        (a,) = _one([_row(behind=0, code_behind=0, unmerged=0)], abandon_stale_behind=0)
        assert _effect(a) != "abandon_stale_backlog"

    def test_unmeasured_code_behind_is_never_abandoned(self):
        """code_behind is None (could not measure): never guessed clean, never abandoned."""
        (a,) = _one([_row(behind=100, code_behind=None, unmerged=0)], abandon_stale_behind=0)
        assert _effect(a) != "abandon_stale_backlog"

    def test_an_adopted_tree_is_never_auto_abandoned(self):
        """The harness's own live tree is still in use: not settled automatically."""
        row = _row(behind=100, code_behind=0, unmerged=0)
        row["adopted"] = True
        (a,) = _one([row], abandon_stale_behind=0)
        assert _effect(a) != "abandon_stale_backlog"

    def test_the_threshold_is_respected(self):
        (a,) = _one([_row(behind=5, code_behind=0, unmerged=0)], abandon_stale_behind=10)
        assert _effect(a) != "abandon_stale_backlog"

    def test_a_stale_backlog_expired_lease_is_abandoned_not_expired(self):
        """The crashed-lease stale tree is settled by abandon, not re-claimed to re-crash."""
        (a,) = _one(
            [_row(kind="expired_lease", behind=100, code_behind=0, unmerged=0)],
            abandon_stale_behind=0,
        )
        assert _effect(a) == "abandon_stale_backlog"


class TestAbandonApply:
    def test_dirty_diff_exported_then_abandoned(self, repo, tmp_path, monkeypatch):
        import importlib

        from ddflow.infra.log import EventLog
        from ddflow.services import recovery as SR

        # `ddflow.api.lifecycle.complete` is the PACKAGE (its `abandon` is re-exported);
        # `patched` binds to what `_abandon_stale_backlog` resolves at call time.
        complete_mod = importlib.import_module("ddflow.api.lifecycle.complete")

        wt = tmp_path / "extra"
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-q", str(wt), "-b", "scratch"],
            check=True,
        )
        f = wt / "README.md"
        f.write_text(f.read_text() + "uncommitted line\n")

        calls: list[tuple[str, str]] = []

        def fake_abandon(r, item, *a, **k):
            calls.append((item, k.get("reason", "")))
            return O.Outcome(kind="item.abandoned", data={"id": item}, exit=0)

        monkeypatch.setattr(complete_mod, "abandon", fake_abandon)

        action = RP.Action(
            "T1",
            RP.SAFE_AUTO,
            "ddflow abandon T1 --reason stale-backlog",
            "stale backlog",
            0,
            {"effect": "abandon_stale_backlog", "worktree": str(wt), "dirty_files": 1},
        )
        rows = SR.apply(repo, EventLog(repo, "a"), "a", [action])
        assert rows[0]["applied"] is True, rows
        assert calls == [("T1", "stale-backlog")]
        patch = repo / ".ddflow" / "local" / "salvage" / "T1.dirty.patch"
        assert patch.exists()
        assert "uncommitted line" in patch.read_text()


def test_plan_flags_a_stale_backlog_orphan_end_to_end(repo):
    """`ddflow recover --all --plan --json` emits the SAFE_AUTO abandon action for an
    orphan whose branch is behind only in `.ddflow/` (code_behind 0) with no merge work."""
    from ddflow.api import lifecycle as LC
    from ddflow.infra.log import EventLog

    run_cli(repo, "init")
    import re

    cfg = repo / ".ddflow" / "config.toml"
    text = re.sub(r"(?m)^(ttl_s|grace_s) = .*\n", "", cfg.read_text())
    cfg.write_text(text.replace("[lease]\n", "[lease]\nttl_s = 1\ngrace_s = 0\n", 1))

    # Commit every NON-event init artifact (.gitignore/.gitattributes/config.toml) BEFORE
    # the worktree forks, so the later advance commit of an event-log-only change is the
    # only thing the orphan is behind on -- code_behind stays 0, not 1 (those root files
    # are "code" paths, not under `.ddflow/`).
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    log.append("task.added", "T1", {"parent": "P1", "title": "t", "globs": ["src/*"]})
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "setup"], check=True)

    out = LC.claim(repo, "T1", agent="crashed")
    assert out.exit == 0, out.reason
    LC.release(repo, "T1", note="test")
    # Advance main with a commit that touches nothing outside `.ddflow/`: code_behind 0.
    log.append("task.added", "T2", {"parent": "P1", "title": "advance", "globs": ["x/*"]})
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "events-only"], check=True)

    code, out, _ = run_cli(repo, "--json", "recover", "--all", "--plan")
    assert code == 0, out
    rows = json.loads(out)
    assert any(
        r.get("cls") == "safe_auto"
        and r.get("evidence", {}).get("effect") == "abandon_stale_backlog"
        for r in rows
    ), rows
