"""CN-submodule-detect: a lease never crosses a submodule, and a claim's tree is verified.

Silent mis-scoping is the worst case: an uninitialised submodule is an EMPTY directory in a
fresh worktree, and every git command run inside it answers for the PARENT repository. So a
lease whose globs reach into a submodule is refused (D-constellation: cross-boundary leases
are refused, paired items are the fix), and a claim verifies the tree it hands over.
"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import run_cli, write_config
from submodule_fixture import SUB, fresh_tree, git, with_submodule

from ddflow.core import submodules as CS
from ddflow.services import submodules as SS

# -- the pure reading of globs against submodule paths ----------------------------------------


@pytest.mark.parametrize(
    "globs",
    [["**"], ["vendor/**"], ["**/*.c"], ["src/app.py", "vendor/lib/lib.c"], ["vendor/lib"]],
)
def test_globs_that_reach_into_or_span_a_submodule_cross_it(globs):
    cross = CS.crossings(globs, [SUB])
    if globs == ["vendor/lib"]:
        assert cross == [], "a lease wholly inside one submodule crosses nothing"
        return
    assert cross, globs
    assert all(c.submodule == SUB for c in cross)


@pytest.mark.parametrize(
    "globs",
    [["src/**"], ["README.md"], ["vendor/other.c"], ["vendor/lib/lib.c", "vendor/lib/*.h"], []],
)
def test_globs_clear_of_the_submodule_or_wholly_inside_it_do_not_cross(globs):
    assert CS.crossings(globs, [SUB]) == [], globs


def test_a_lease_wholly_inside_a_submodule_is_told_so():
    assert CS.inside(["vendor/lib/lib.c"], [SUB]) == {SUB: ["vendor/lib/lib.c"]}
    assert CS.inside(["src/**"], [SUB]) == {}


def test_a_crossing_names_the_glob_and_the_submodule():
    (c,) = CS.crossings(["vendor/**"], [SUB])
    assert (c.glob, c.submodule) == ("vendor/**", SUB)
    assert SUB in c.text() and "vendor/**" in c.text()


def test_a_submodule_path_with_wildcard_characters_is_read_literally():
    odd = "vendor/li?[b]"
    assert CS.crossings(["vendor/li[?][[]b]/**"], [odd]) == []  # wholly inside, spelled as itself
    assert CS.crossings(["vendor/**"], [odd])
    assert CS.crossings(["vendor/li*/**"], [odd]), "a wildcard spelled in the glob is not the path"
    from ddflow.services import submodule_text as ST

    assert "--globs 'vendor/li[?][[]b]/**'" in ST.cross_refusal("T1", CS.crossings(["**"], [odd]))


def test_inside_reads_a_one_shot_iterator_for_every_submodule():
    found = CS.inside(iter(["a/x.c", "b/y.c"]), ["a", "b"])
    assert found == {"a": ["a/x.c"], "b": ["b/y.c"]}


# -- detecting submodules and verifying a tree ------------------------------------------------


def test_detect_finds_the_declared_and_tracked_submodule(repo):
    with_submodule(repo)
    (found,) = SS.detect(repo)
    assert found.path == SUB
    assert found.declared and found.gitlink
    assert found.url.endswith("lib-origin")


def test_a_directory_that_is_no_repository_has_no_submodules_and_claims_still_work(tmp_path):
    assert SS.detect(tmp_path) == []
    run_cli(tmp_path, "init")
    run_cli(tmp_path, "task", "add", "T1", "--title", "T1 fixture", "--globs", "**")
    assert run_cli(tmp_path, "claim", "T1", "--no-worktree", agent="a")[0] == 0


def test_detect_is_empty_for_a_repository_without_submodules(repo):
    assert SS.detect(repo) == []


def test_a_fresh_worktree_reports_each_submodule_uninitialised(repo):
    with_submodule(repo)
    tree = fresh_tree(repo)
    found = SS.problems(tree, SS.detect(tree))
    assert [p.path for p in found] == [SUB]
    assert found[0].kind == "uninitialised"
    assert f"git -C {tree} submodule update --init --recursive" in found[0].fix(tree)


def test_an_initialised_worktree_has_no_problems(repo):
    with_submodule(repo)
    tree = fresh_tree(repo)
    git(tree, "submodule", "update", "--init", "--recursive")
    assert SS.problems(tree, SS.detect(tree)) == []


def test_a_dangling_git_pointer_is_a_problem_not_a_fall_through(repo):
    with_submodule(repo)
    tree = fresh_tree(repo)
    git(tree, "submodule", "update", "--init", "--recursive")
    (tree / SUB / ".git").write_text("gitdir: ../../../nowhere/modules/lib\n")
    (found,) = SS.problems(tree, SS.detect(tree))
    assert found.kind == "pointer"


def test_a_file_where_the_submodule_belongs_is_a_stray_not_an_empty_directory(repo):
    with_submodule(repo)
    tree = fresh_tree(repo)
    (tree / SUB).rmdir()
    (tree / SUB).write_text("not a directory\n")
    (found,) = SS.problems(tree, SS.detect(tree))
    assert found.kind == "stray"


def test_files_without_a_git_entry_are_named_as_the_parents(repo):
    with_submodule(repo)
    tree = fresh_tree(repo)
    (tree / SUB).mkdir(parents=True, exist_ok=True)
    (tree / SUB / "stray.txt").write_text("x\n")
    (found,) = SS.problems(tree, SS.detect(tree))
    assert found.kind == "stray"
    assert f"mv -- {shlex.quote(str(tree / SUB))} " in found.fix(tree)
    assert shlex.quote(f"{tree / SUB}.ddflow-stray") in found.fix(tree)
    (tree / f"{SUB}.ddflow-stray").mkdir()  # a taken name is not reused
    (again,) = SS.problems(tree, SS.detect(tree))
    assert shlex.quote(f"{tree / SUB}.ddflow-stray2") in again.fix(tree)


def test_the_move_aside_name_is_never_another_submodules_path():
    tree = Path("/nonexistent-tree")
    taken = {tree / "vendor", tree / "vendor.ddflow-stray"}
    assert SS._aside(tree / "vendor", taken) == tree / "vendor.ddflow-stray2"


# -- the claim: a cross-boundary lease is refused ---------------------------------------------


def _seed(repo: Path, globs: str, item: str = "T1") -> None:
    with_submodule(repo)
    run_cli(repo, "init")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", item, "--title", f"{item} fixture", "--globs", globs)


def test_a_claim_whose_globs_cross_a_submodule_is_refused_with_the_next_calls(repo):
    _seed(repo, "vendor/**")
    code, out, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="a")
    text = out + err
    assert code == 3, text
    assert SUB in text and "vendor/**" in text, text
    assert "ddflow split T1" in text, text  # paired items
    assert "ddflow claim T1 --globs" in text, text  # narrow
    assert "submodules.cross_lease" in text, text  # the knob, by name
    # nothing was leased
    assert run_cli(repo, "claim", "T1", "--no-worktree", "--globs", "src/app.py", agent="a")[0] == 0


def test_a_claim_with_globs_given_on_the_command_line_is_judged_too(repo):
    _seed(repo, "src/app.py")
    code, out, err = run_cli(repo, "claim", "T1", "--no-worktree", "--globs", "**", agent="a")
    assert code == 3, out + err
    assert SUB in out + err


def test_every_crossed_submodule_gets_its_own_paired_item_call():
    from ddflow.services import submodule_text as ST

    text = ST.cross_refusal("T1", CS.crossings(["**"], ["a", "b"]))
    assert "--into T1-outer --into T1-sub0 --into T1-sub1" in text, text
    assert "ddflow update T1-sub0 --globs 'a/**'" in text, text
    assert "ddflow update T1-sub1 --globs 'b/**'" in text, text


def test_the_next_calls_quote_paths_with_spaces():
    from ddflow.services import submodule_text as ST
    from ddflow.services import submodules as SS_

    text = ST.cross_refusal("T1", CS.crossings(["**"], ["my sub"]))
    assert "--globs 'my sub/**'" in text, text
    fix = SS_.Problem("sub", "uninitialised", "x").fix("/tmp/my repo")
    assert fix == "git -C '/tmp/my repo' submodule update --init --recursive"
    stray = SS_.Problem("vendor", "stray", "x").fix("/tmp/my repo")
    assert stray.startswith(
        "mv -- '/tmp/my repo/vendor' '/tmp/my repo/vendor.ddflow-stray' && git -C "
    )
    assert "rm -- '/tmp/my repo/vendor/.git'" in SS_.Problem("vendor", "pointer", "x").fix(
        "/tmp/my repo"
    )


def test_a_repository_git_cannot_list_refuses_rather_than_reading_none(repo):
    _seed(repo, "vendor/**")
    gm = repo / ".gitmodules"
    gm.unlink()
    gm.mkdir()  # a directory where the file is: git cannot read it
    code, out, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="a")
    text = out + err
    assert code == 3 and "could not list the submodules" in text, text
    assert not write_config(repo, [("submodules.cross_lease", "warn")], local=True)[0]
    code, out, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="a")
    assert code == 0 and "could not list" in out + err, out + err


def test_an_unlistable_tree_refuses_or_warns_by_the_knob_and_the_view_says_nothing(
    repo, monkeypatch
):
    from ddflow.api import lifecycle as _lc  # noqa: F401 -- the claim package, imported whole
    from ddflow.api.lifecycle import claim_submodules as CSM
    from ddflow.api.submodules import submodules_view
    from ddflow.config import Config

    monkeypatch.setattr(SS, "detect", lambda _tree: None)
    wt = type("Wt", (), {"path": repo})()
    cfg = Config()
    refused = CSM._tree_check(cfg, "T1", wt)
    assert not refused and "could not list the submodules" in refused.reason
    cfg.submodules.verify_tree = "warn"
    assert "could not list" in CSM._tree_check(cfg, "T1", wt)
    cfg.submodules.verify_tree = "off"
    assert CSM._tree_check(cfg, "T1", wt) is None
    run_cli(repo, "init")
    view = submodules_view(repo)
    assert view.exit == 2 and "submodules" not in view.data, view.data


def test_the_view_says_so_on_the_command_line_when_git_cannot_list(repo):
    _seed(repo, "vendor/**")
    gm = repo / ".gitmodules"
    gm.unlink()
    gm.mkdir()
    code, out, err = run_cli(repo, "submodules")
    assert code == 2 and "could not list the submodules" in out + err, (code, out, err)
    assert "Traceback" not in out + err


def test_a_warn_knob_lets_the_claim_through_and_says_so(repo):
    _seed(repo, "vendor/**")
    error, _ = write_config(repo, [("submodules.cross_lease", "warn")], local=True)
    assert not error
    code, out, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="a")
    assert code == 0, out + err
    assert SUB in out + err and "vendor/**" in out + err


def test_an_off_knob_is_silent(repo):
    _seed(repo, "vendor/**")
    assert not write_config(repo, [("submodules.cross_lease", "off")], local=True)[0]
    code, out, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="a")
    assert code == 0 and SUB not in out + err, out + err


def test_a_repository_without_submodules_is_untouched(repo):
    run_cli(repo, "init")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "**")
    assert run_cli(repo, "claim", "T1", "--no-worktree", agent="a")[0] == 0


# -- the claim: the tree it binds is verified -------------------------------------------------


def test_a_claim_into_a_tree_with_an_uninitialised_submodule_fails_loudly(repo):
    _seed(repo, "src/app.py")
    code, out, err = run_cli(repo, "claim", "T1", agent="a")
    text = out + err
    assert code == 3, text
    assert SUB in text and "not initialised" in text, text
    tree = repo / ".ddflow" / "worktrees" / "T1"
    assert f"git -C {tree} submodule update --init --recursive" in text, text
    assert "ddflow claim T1" in text, text
    assert "submodules.verify_tree" in text, text


def test_the_claim_lands_once_the_submodule_is_initialised(repo):
    _seed(repo, "src/app.py")
    assert run_cli(repo, "claim", "T1", agent="a")[0] == 3
    tree = repo / ".ddflow" / "worktrees" / "T1"
    git(tree, "submodule", "update", "--init", "--recursive")
    code, out, err = run_cli(repo, "claim", "T1", agent="a")
    assert code == 0, out + err


def test_warn_for_the_tree_check_claims_and_names_the_problem(repo):
    _seed(repo, "src/app.py")
    assert not write_config(repo, [("submodules.verify_tree", "warn")], local=True)[0]
    code, out, err = run_cli(repo, "claim", "T1", agent="a")
    assert code == 0, out + err
    assert SUB in out + err and "not initialised" in out + err


# -- the surface: one action on an existing family --------------------------------------------


def test_the_view_reports_submodules_and_an_items_crossing(repo):
    _seed(repo, "vendor/**")
    code, out, err = run_cli(repo, "submodules", "--item", "T1")
    text = out + err
    assert code == 0, text
    assert SUB in text and "vendor/**" in text, text


def test_the_command_is_an_action_of_the_view_family_not_a_new_tool():
    from ddflow.surfaces.declared import all_commands

    (cmd,) = [c for c in all_commands() if c.path == ("submodules",)]
    assert cmd.family == "ddflow_view" and cmd.action == "submodules"
