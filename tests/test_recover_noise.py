"""RC-recover-cleanup: the harness's own adopted worktrees are one line, not a problem each; the
recoverable counts of `status` and `recover` agree; an open item whose tree is gone and holds
nothing is released by `recover --apply`."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import lifecycle as LC
from ddflow.infra.log import EventLog
from ddflow.services import leases as L
from ddflow.surfaces.commands.reporting import _warning_lines, render_recover
from ddflow.views.markdown import harness_line, harness_quiet, split_harness


def _rec(item: str, *, adopted: bool, salvageable: bool | None, dirty: int = 0, tree: str = ""):
    return L.Recovery(
        item,
        "(none)",
        "orphan_worktree",
        adopted=adopted,
        worktree=f"/x/{tree or item}",
        salvageable=salvageable,
        dirty_files=dirty,
        advice=f"advice for {item}",
    )


ROWS = [
    _rec("H1", adopted=True, salvageable=False),
    _rec("H2", adopted=True, salvageable=False, tree="H1"),
    _rec("H3", adopted=True, salvageable=False),
    _rec("OWN", adopted=False, salvageable=True, dirty=2),
    _rec("DIRTY-ADOPTED", adopted=True, salvageable=True, dirty=1),
]


def test_only_a_clean_adopted_orphan_is_a_harness_tree():
    assert [harness_quiet(r) for r in ROWS] == [True, True, True, False, False]
    own, n = split_harness(ROWS)
    assert [r.item for r in own] == ["OWN", "DIRTY-ADOPTED"] and n == 3
    assert harness_line(3) == "3 harness worktree(s), not ddflow's: left to the harness"


def test_recover_prints_one_line_for_the_harness_trees_and_counts_the_rest():
    own, n = split_harness(ROWS)
    out = type("O", (), {})()
    out.data = {
        "count": len(own),
        "salvageable": 2,
        "harness": n,
        "_render": {"found": own, "salvageable": own, "harness": n},
    }
    out.footer = ""
    text = render_recover(out, None)
    assert text.startswith("2 recoverable situation(s); 2 may contain work")
    assert "3 harness worktree(s), not ddflow's" in text
    assert "H1" not in text and "H2" not in text and "OWN" in text


def test_status_and_recover_count_the_same_rows():
    own, n = split_harness(ROWS)
    status = "\n".join(_warning_lines({"recoverable": own, "findings": [], "harness": n}))
    assert "2 recoverable situation(s)" in status and "3 harness worktree(s)" in status


def test_recover_apply_releases_an_open_item_whose_tree_is_gone_and_empty(repo):
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "Phase one"})
    log.append("task.added", "T1", {"parent": "P1", "title": "T1", "globs": ["f.txt"]})
    out = LC.claim(repo, "T1", agent="worker")
    tree = Path(out.data["worktree"])
    LC.release(repo, "T1", agent="worker")
    subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(tree)], check=True)
    branch = out.data["branch"]
    subprocess.run(["git", "-C", str(repo), "branch", "-D", branch], check=True)
    code, text, _ = run_cli(repo, "recover")
    assert code == 0 and "T1" in text and "worktree is gone" in text, text
    code, _, err = run_cli(repo, "recover", "--apply")
    assert code in (0, 2), err
    code, text, _ = run_cli(repo, "recover")
    assert code == 2 and "T1" not in text, text
    assert [e.kind for e in EventLog(repo).read_all()].count("worktree.removed") == 1


def test_a_gone_tree_whose_branch_holds_commits_is_not_released(repo):
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "Phase one"})
    log.append("task.added", "T1", {"parent": "P1", "title": "T1", "globs": ["f.txt"]})
    out = LC.claim(repo, "T1", agent="worker")
    tree = Path(out.data["worktree"])
    (tree / "f.txt").write_text("work\n")
    subprocess.run(["git", "-C", str(tree), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(tree), "commit", "-qm", "work"], check=True)
    LC.release(repo, "T1", agent="worker")
    subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(tree)], check=True)
    run_cli(repo, "recover", "--apply")
    assert "worktree.removed" not in [e.kind for e in EventLog(repo).read_all()]
    code, text, _ = run_cli(repo, "recover")
    assert code == 0 and "T1" in text, text


def test_the_harness_line_survives_findings_only_and_an_empty_list():
    status = "\n".join(_warning_lines({"recoverable": [], "findings": [object()], "harness": 4}))
    assert "1 loop finding(s)" in status and "4 harness worktree(s), not ddflow's" in status
    assert "Nothing" not in status


def test_recover_with_only_harness_trees_says_so(repo, monkeypatch):
    run_cli(repo, "init")
    harness_only = [_rec("H1", adopted=True, salvageable=False)]
    monkeypatch.setattr(L, "sweep", lambda *a, **k: harness_only)
    from ddflow.api import reporting as R

    out = R.recover(repo)
    assert out.exit == 2 and "1 harness worktree(s), not ddflow's" in out.reason
