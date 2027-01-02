"""The drift notice (DX-drift-notice, D-drift-measure): one line that says the base moved.

The policy first (pure: `[sync].notify`, `relevant_commits`, only-the-event-log-moved), then real git
trees: relevant against unrelated commits, once per change of the base's tip per surface, a quiet
evaluation that remembers the tip, and the rule that nothing here ever raises or refuses.
"""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import drift as D
from ddflow.services import drift_notice as N


def rep(behind=3, relevant=1, code=3, rules=()):
    commits = tuple(D.Commit(f"c{i}", "s", (f"f{i}.py",)) for i in range(behind))
    rel = tuple(D.Commit(f"r{i}", "s", ("a.py", "pkg/b.py")) for i in range(relevant))
    return D.DriftReport("main", behind, 0, commits or rel, rel, tuple(rules), code_behind=code)


# -- the policy -----------------------------------------------------------------------------


def test_the_line_names_the_count_the_relevant_ones_and_the_files_and_says_what_to_run():
    text = N.text_of(
        rep(behind=3, relevant=2), ["a.py", "pkg/**"], notify="relevant", relevant_commits=1
    )
    assert text == "main moved: 3 commits, 2 touch your files (a.py, pkg/b.py); run ddflow sync"
    one = N.text_of(rep(behind=1, relevant=1), ["a.py"], notify="all", relevant_commits=1)
    assert one.startswith("main moved: 1 commit, 1 touches your files")


def test_off_says_nothing_and_a_tree_not_behind_or_behind_only_in_the_event_log_is_quiet():
    assert N.text_of(rep(), ["a.py"], notify="off", relevant_commits=1) == ""
    assert N.text_of(D.DriftReport("main", 0), ["a.py"], notify="all", relevant_commits=1) == ""
    assert (
        N.text_of(rep(behind=4, relevant=0, code=0), ["a.py"], notify="all", relevant_commits=1)
        == ""
    )
    assert (
        N.text_of(
            D.DriftReport("main", None, detail="git failed"), [], notify="all", relevant_commits=1
        )
        == ""
    )


def test_relevant_needs_enough_touches_all_speaks_for_any_code_and_rules_always_speak():
    unrelated = rep(behind=3, relevant=0, code=3)
    assert N.text_of(unrelated, ["a.py"], notify="relevant", relevant_commits=1) == ""
    says = N.text_of(unrelated, ["a.py"], notify="all", relevant_commits=1)
    assert "3 touch code, none of your files" in says
    two = rep(behind=3, relevant=1)
    assert (
        N.text_of(two, ["a.py"], notify="relevant", relevant_commits=2) == ""
    )  # one touch is under 2
    assert N.text_of(two, ["a.py"], notify="relevant", relevant_commits=0)  # 0 speaks for any touch
    ruled = rep(behind=2, relevant=0, code=0, rules=("docs/rules.md",))
    assert "the rules changed there: docs/rules.md" in N.text_of(
        ruled, [], notify="relevant", relevant_commits=9
    )


def test_a_long_file_list_is_cut_to_three_and_counted():
    commits = tuple(D.Commit("x", "s", tuple(f"d/{i}.py" for i in range(6))) for _ in range(1))
    r = D.DriftReport("main", 1, 0, commits, commits, (), code_behind=1)
    assert "(d/0.py, d/1.py, d/2.py +3)" in N.text_of(
        r, ["d/**"], notify="relevant", relevant_commits=1
    )


def test_the_tip_decides_whether_to_say_it_again():
    assert N.decide("line", "t1", "") == ("line", True)  # first time: say it, remember
    assert N.decide("line", "t1", "t1") == ("", False)  # the same tip: already told
    assert N.decide("", "t2", "t1") == ("", True)  # a quiet evaluation remembers the tip
    assert N.decide("line", "", "") == ("line", False)  # an unresolvable tip is never remembered


# -- real trees -------------------------------------------------------------------------------


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(root: Path, name: str, text: str = "x\n") -> None:
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(text)
    git(root, "add", "-A")
    git(root, "commit", "-qm", f"touch {name}")


@pytest.fixture
def tree(tmp_path):
    # A checkout path containing "off" must not affect the notify-setting assertions.
    root = tmp_path / "handoff" / "proj"
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@e.com")
    git(root, "config", "user.name", "T")
    git(root, "config", "commit.gpgsign", "false")
    commit(root, ".gitignore", ".ddflow/\n")  # the machine-local state is never committed
    commit(root, "a.py")
    commit(root, "b.py")
    git(root, "switch", "-q", "-c", "feat")
    commit(root, "feat.py")
    return root


def base_moves(root: Path, *names: str) -> None:
    git(root, "switch", "-q", "main")
    for n in names:
        commit(root, n, uuid.uuid4().hex)
    git(root, "switch", "-q", "feat")


def cfg_of(root: Path, **knobs) -> Config:
    if knobs:
        p = root / ".ddflow" / "config.toml"
        p.parent.mkdir(exist_ok=True)
        p.write_text(
            "[sync]\n" + "".join(f"{k} = {v!r}\n".replace("'", '"') for k, v in knobs.items())
        )
    return Config.load(root)


def test_a_relevant_commit_on_the_base_is_said_once_and_an_unrelated_one_is_not(tree):
    cfg = cfg_of(tree)
    base_moves(tree, "other.py")
    assert (
        N.line(tree, tree, "heartbeat", cfg=cfg, item_globs=["a.py"]) == ""
    )  # not the item's files
    base_moves(tree, "a.py")
    said = N.line(tree, tree, "heartbeat", cfg=cfg, item_globs=["a.py"])
    assert (
        said.startswith("main moved:")
        and "1 touches your files (a.py)" in said
        and said.endswith("run ddflow sync")
    )
    assert N.line(tree, tree, "heartbeat", cfg=cfg, item_globs=["a.py"]) == ""  # the same tip: once
    base_moves(tree, "a.py")  # the tip changed: told again, counting only what is new
    again = N.line(tree, tree, "heartbeat", cfg=cfg, item_globs=["a.py"])
    assert again.startswith("main moved: 1 commit,")


def test_each_surface_is_told_once_on_its_own(tree):
    cfg = cfg_of(tree)
    base_moves(tree, "a.py")
    first = N.line(tree, tree, "heartbeat", cfg=cfg, item_globs=["a.py"])
    assert first and N.line(tree, tree, "brief", cfg=cfg, item_globs=["a.py"]) == first
    assert N.line(tree, tree, "brief", cfg=cfg, item_globs=["a.py"]) == ""
    assert N.line(tree, tree, "hook", cfg=cfg, item_globs=["a.py"]) == first


def test_notify_all_says_an_unrelated_code_change_and_off_says_and_writes_nothing(tree):
    base_moves(tree, "other.py")
    assert "none of your files" in N.line(
        tree, tree, "hook", cfg=cfg_of(tree, notify="all"), item_globs=["a.py"]
    )
    before = N.state_path(tree).read_text()
    base_moves(tree, "more.py")
    off = cfg_of(tree, notify="off")
    assert N.line(tree, tree, "hook", cfg=off, item_globs=["a.py"]) == ""
    assert N.state_path(tree).read_text() == before


def test_a_tree_that_is_not_behind_or_not_git_or_gone_is_quiet_and_never_raises(tree, tmp_path):
    cfg = cfg_of(tree)
    assert N.line(tree, tree, "heartbeat", cfg=cfg, item_globs=["a.py"]) == ""  # not behind
    assert N.line(tree, tmp_path / "nope", "heartbeat", cfg=cfg) == ""  # a path that does not exist
    plain = tmp_path / "plain"
    plain.mkdir()
    assert N.line(tree, plain, "heartbeat", cfg=cfg) == ""  # not a git tree


def test_a_state_file_that_cannot_be_written_says_nothing_rather_than_repeating(tree):
    base_moves(tree, "a.py")
    blocker = tree / ".ddflow"
    blocker.mkdir(exist_ok=True)
    (blocker / "local").write_text("a file where the directory should be")
    assert N.line(tree, tree, "hook", cfg=cfg_of(tree), item_globs=["a.py"]) == ""


def test_once_false_answers_every_call_without_remembering(tree):
    cfg = cfg_of(tree)
    base_moves(tree, "a.py")
    a = N.line(tree, tree, "brief", cfg=cfg, item_globs=["a.py"], once=False)
    assert a and N.line(tree, tree, "brief", cfg=cfg, item_globs=["a.py"], once=False) == a
    assert not N.state_path(tree).exists()


def test_the_knobs_are_declared_with_their_defaults_and_refuse_a_negative_count():
    from ddflow.config_sections._docs import DECLARED

    cfg = Config.load()
    assert cfg.sync.notify == "relevant" and cfg.sync.relevant_commits == 1
    assert DECLARED["sync.relevant_commits"].check(-1) and not DECLARED[
        "sync.relevant_commits"
    ].check(3)


def test_two_processes_each_keep_their_own_entry_in_the_shared_state(tree, tmp_path):
    """Review finding: a read-modify-write of the shared file lost a concurrent entry, which told
    the same news twice. Entries are merged UNDER a lock, only the caller's key changes."""
    import threading

    keys = [f"hook:/tree/{i}" for i in range(12)]
    threads = [
        threading.Thread(target=N._remember, args=(tree, k, f"tip{i}")) for i, k in enumerate(keys)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    saved = N._load(tree)
    assert saved == {k: f"tip{i}" for i, k in enumerate(keys)}


def test_side_branch_sync_merge_does_not_trigger_relevant_drift_notice(tree):
    """B-drift-side-sync-echo: a side-branch sync merge merged into main must not trigger a
    misleading 'touches your files' drift notice when HEAD already has that base change."""
    git(tree, "switch", "-q", "main")
    git(tree, "switch", "-q", "-c", "side")
    commit(tree, "other.py")
    git(tree, "switch", "-q", "main")
    commit(tree, "a.py", "from-main\n")
    git(tree, "switch", "-q", "-c", "feat-after-main")
    commit(tree, "feat2.py")

    git(tree, "switch", "-q", "side")
    git(tree, "merge", "-q", "--no-ff", "-m", "sync main", "main")
    git(tree, "switch", "-q", "main")
    git(tree, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    git(tree, "switch", "-q", "feat-after-main")

    assert N.line(tree, tree, "heartbeat", cfg=cfg_of(tree), item_globs=["a.py"]) == ""
    said = N.line(
        tree, tree, "hook", cfg=cfg_of(tree, notify="all"), item_globs=["a.py"], once=False
    )
    assert "none of your files" in said
