"""A running ddflow that imported from a foreign lane's worktree is detected, and the
shared editable install is repointed back at the primary.

Found 2026-11-05 on B-hy-stop-protocol (bug B-cli-ran-code-from-another-lanes-worktree):
a `ddflow review` imported its code from `.ddflow/worktrees/fix-B-ci-guards-unran-blocks-red-main`,
a DIFFERENT lane's tree, because the shared venv's editable install (`.pth`/`direct_url.json`)
had been repointed there; when that tree merged and was removed a lazy re-export raised
ModuleNotFoundError. Importing from the caller's OWN tree is legitimate; importing from any
other linked worktree is not — it runs another lane's unmerged code that dies when the
tree goes.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from helpers import git_quiet as _git

from ddflow.infra import paths as PATHS
from ddflow.services import install_info as I


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    """A ddflow-shaped primary checkout and a linked worktree of it."""
    primary = tmp_path / "ddflow"
    (primary / "ddflow").mkdir(parents=True)
    (primary / "ddflow" / "__init__.py").write_text("")
    _git(primary, "init", "-q", "-b", "main")
    _git(primary, "-c", "user.email=t@e", "-c", "user.name=t", "add", ".")
    _git(primary, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "x")
    tree = tmp_path / "wt"
    _git(primary, "worktree", "add", "-q", str(tree), "-b", "feature")
    monkeypatch.setattr(PATHS, "package_parent", tree.resolve)
    return primary.resolve(), tree.resolve()


def test_running_from_a_linked_worktree_is_detected_with_its_primary(checkout):
    """The detector names the worktree the package imported from and its primary; that it
    is FOREIGN (not the caller's own tree) is the CLI guard's decision, tested below."""
    primary, tree = checkout
    launch = I.foreign_launch_root()
    assert launch is not None
    assert launch.worktree == tree
    assert launch.primary == primary


def test_running_from_the_primary_itself_is_not_foreign(checkout, monkeypatch):
    primary, _tree = checkout
    monkeypatch.setattr(PATHS, "package_parent", lambda: primary)
    assert I.foreign_launch_root() is None


def test_ddflows_own_scratch_tree_is_not_foreign(checkout, monkeypatch, tmp_path):
    """A ``ddflow-*`` tree directly under the temp dir is ddflow's OWN throwaway scratch,
    not another lane's unmerged branch: importing from it is legitimate (B267ff88849 — the
    ci pre-push run lives in one). A lane's tree is never a sibling of the temp root."""
    import tempfile

    primary, _tree = checkout
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    scratch = tmp_path / "ddflow-ci.abc123"
    _git(primary, "worktree", "add", "-q", str(scratch), "--detach")
    monkeypatch.setattr(PATHS, "package_parent", scratch.resolve)
    assert I.foreign_launch_root() is None


def test_a_non_ddflow_repository_worktree_is_not_foreign(tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q", "-b", "main")
    _git(
        other,
        "-c",
        "user.email=t@e",
        "-c",
        "user.name=t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "x",
    )
    tree = tmp_path / "wt"
    _git(other, "worktree", "add", "-q", str(tree), "-b", "f")
    monkeypatch.setattr(PATHS, "package_parent", tree.resolve)
    assert I.foreign_launch_root() is None


def _editable_site(tmp_path: Path, tree: Path) -> Path:
    site = tmp_path / "site-packages"
    site.mkdir(parents=True)
    info = site / "ddflow_mcp-0.2.10.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: ddflow-mcp\nVersion: 0.2.10\n")
    (info / "direct_url.json").write_text(
        json.dumps({"url": tree.as_uri(), "dir_info": {"editable": True}})
    )
    (site / "_editable_impl_ddflow_mcp.pth").write_text(str(tree) + "\n")
    return site


def test_the_shared_editable_install_is_repointed_at_the_primary(tmp_path, monkeypatch):
    primary = tmp_path / "prj"
    tree = tmp_path / "wt"
    tree.mkdir()
    site = _editable_site(tmp_path, tree)
    monkeypatch.syspath_prepend(str(site))
    assert I.repoint_shared_editable(tree, primary) is True
    assert (site / "_editable_impl_ddflow_mcp.pth").read_text().strip() == str(primary)
    record = json.loads((site / "ddflow_mcp-0.2.10.dist-info" / "direct_url.json").read_text())
    assert record["url"] == primary.as_uri()
    assert record["dir_info"] == {"editable": True}


def test_a_primary_pointing_editable_install_is_left_alone(tmp_path, monkeypatch):
    primary = tmp_path / "prj"
    tree = tmp_path / "other-tree"
    tree.mkdir()
    site = _editable_site(tmp_path, primary)
    monkeypatch.syspath_prepend(str(site))
    assert I.repoint_shared_editable(tree, primary) is False
    assert (site / "_editable_impl_ddflow_mcp.pth").read_text().strip() == str(primary)


def test_the_pth_is_repointed_through_a_symlinked_path(tmp_path, monkeypatch):
    """The `.pth` names the import root as the installer wrote it, possibly through a
    symlink (`/tmp` -> `/private/tmp`): repoint matches it RESOLVED or the refusal that
    heals the URL strands the foreign tree and locks the CLI out."""
    real = tmp_path / "real"
    real.mkdir()
    tree = tmp_path / "ln"
    tree.symlink_to(real)
    primary = tmp_path / "prj"
    site = _editable_site(tmp_path, tree)
    monkeypatch.syspath_prepend(str(site))
    assert I.repoint_shared_editable(tree.resolve(), primary) is True
    assert (site / "_editable_impl_ddflow_mcp.pth").read_text().strip() == str(primary)


@pytest.mark.real_foreign_guard
def test_the_cli_guard_allows_the_callers_own_tree(checkout, monkeypatch):
    """The bug says the caller's OWN tree is legitimate; the guard must not touch it."""
    from ddflow.infra import worktree as W
    from ddflow.surfaces import cli as CLI

    _primary, tree = checkout
    monkeypatch.setattr(PATHS, "package_parent", lambda: tree)
    monkeypatch.setattr(
        W, "current", lambda start: W.Worktree(item="", path=tree, branch="b", base="")
    )
    assert CLI._guard_foreign_launch() == CLI.OK


@pytest.mark.real_foreign_guard
def test_the_cli_guard_allows_the_callers_own_detached_tree(checkout, monkeypatch):
    """A DETACHED linked worktree the caller stands IN is still their OWN tree: ``W.current``
    refuses to name it (it has no branch to merge later) but that is no reason to read its own
    code as another lane's (B8f627bb7fa — ``ddflow`` run from a detached worktree aborts as a
    foreign import). The on-branch case ``W.current`` names directly; this one is the same
    membership read from the resolved ancestor chain."""
    from ddflow.api.guard_launch import guard_foreign_launch
    from ddflow.core.outcome import OK

    primary, _tree = checkout
    lane = primary.parent / "detached-lane"
    _git(primary, "worktree", "add", "-q", "--detach", str(lane), "HEAD")
    monkeypatch.setattr(PATHS, "package_parent", lane.resolve)
    monkeypatch.chdir(lane)
    assert guard_foreign_launch() == OK


@pytest.mark.real_foreign_guard
def test_the_cli_guard_refuses_a_foreign_tree_and_heals_it(checkout, monkeypatch):
    """Standing in the PRIMARY while importing from a DIFFERENT linked worktree is the
    foreign case this bug records: the guard repoints and refuses instead of running it."""
    from ddflow.infra import worktree as W
    from ddflow.surfaces import cli as CLI

    _primary, tree = checkout
    monkeypatch.setattr(PATHS, "package_parent", lambda: tree)
    monkeypatch.setattr(W, "current", lambda start: None)  # caller at the primary
    monkeypatch.setattr(I, "repoint_shared_editable", lambda foreign, primary: False)
    assert CLI._guard_foreign_launch() == CLI.FAIL


@pytest.mark.real_foreign_guard
def test_identifying_the_caller_failing_refuses_without_repointing(checkout, monkeypatch):
    from ddflow.infra import worktree as W
    from ddflow.surfaces import cli as CLI

    _primary, tree = checkout
    monkeypatch.setattr(PATHS, "package_parent", lambda: tree)

    def broken(_start):
        raise OSError("cwd removed")

    monkeypatch.setattr(W, "current", broken)
    monkeypatch.setattr(I, "repoint_shared_editable", lambda foreign, primary: True)
    assert CLI._guard_foreign_launch() == CLI.FAIL


# --- the guard under a sandboxed TMPDIR, an explicit launch and a genuine foreign launch ---


def test_a_scratch_tree_is_not_foreign_when_the_process_has_its_own_tmpdir(
    checkout, monkeypatch, tmp_path
):
    """Bbaaaba1364: ci's tree is made in the real system temp dir, but a test (the swarm
    pilot's sandbox) runs ddflow with TMPDIR pointed elsewhere, so the process's own temp
    root is NOT the scratch tree's parent. The tree is ddflow's own scratch all the same."""
    primary, _tree = checkout
    system_tmp = tmp_path / "systmp"
    system_tmp.mkdir()
    scratch = system_tmp / "ddflow-ci.abc123"
    _git(primary, "worktree", "add", "-q", str(scratch), "--detach")
    sandbox_tmp = tmp_path / "sandbox-tmp"
    sandbox_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(sandbox_tmp))
    monkeypatch.setattr(I, "SYSTEM_TEMP_DIRS", (system_tmp.resolve(),))
    monkeypatch.setattr(PATHS, "package_parent", scratch.resolve)
    assert I.foreign_launch_root() is None


def test_a_ddflow_named_lane_tree_outside_the_temp_dirs_is_still_foreign(
    checkout, monkeypatch, tmp_path
):
    """The scratch exemption is the temp dir's direct children only: a `ddflow-` name
    elsewhere (a lane tree under .ddflow/worktrees) is another lane's code."""
    primary, _tree = checkout
    lane = tmp_path / "lanes" / "ddflow-looks-like-scratch"
    lane.parent.mkdir()
    _git(primary, "worktree", "add", "-q", str(lane), "--detach")
    monkeypatch.setattr(I, "SYSTEM_TEMP_DIRS", (tmp_path / "elsewhere",))
    monkeypatch.setattr(PATHS, "package_parent", lane.resolve)
    assert I.foreign_launch_root() is not None


def _outsider(tmp_path: Path) -> Path:
    """A repository unrelated to the ddflow checkout (a test's sandbox)."""
    box = tmp_path / "sandbox"
    box.mkdir()
    _git(box, "init", "-q", "-b", "main")
    return box


def test_an_explicit_pythonpath_launch_from_an_unrelated_repository_is_allowed(
    checkout, monkeypatch, tmp_path
):
    """Bc28808f9c3 / Bbaaaba1364: a launcher that put the tree on PYTHONPATH chose its code
    on purpose, and a caller in a repository that is not this one's family has no lane the
    code could be foreign to (the swarm pilot, a pin, an installed-adopt run)."""
    from ddflow.api.guard_launch import guard_foreign_launch
    from ddflow.core.outcome import OK

    _primary, tree = checkout
    monkeypatch.setattr(PATHS, "package_parent", lambda: tree)
    monkeypatch.setenv("PYTHONPATH", str(tree))
    monkeypatch.chdir(_outsider(tmp_path))
    assert guard_foreign_launch() == OK


def test_a_silent_foreign_launch_is_still_refused_from_an_unrelated_repository(
    checkout, monkeypatch, tmp_path, capsys
):
    """No PYTHONPATH names the tree: it came in through the shared editable install, the
    very redirect this guard exists for. Where the caller stands does not excuse it."""
    from ddflow.api.guard_launch import guard_foreign_launch
    from ddflow.core.outcome import FAIL

    _primary, tree = checkout
    monkeypatch.setattr(PATHS, "package_parent", lambda: tree)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setattr(I, "repoint_shared_editable", lambda foreign, primary: False)
    monkeypatch.chdir(_outsider(tmp_path))
    assert guard_foreign_launch() == FAIL
    assert "imported from the linked worktree" in capsys.readouterr().err


def test_an_explicit_pythonpath_does_not_excuse_a_launch_from_the_checkouts_own_family(
    checkout, monkeypatch, capsys
):
    """A hook or an agent standing in the primary (or another lane) that runs a lane's code
    by PYTHONPATH is the foreign launch the guard exists for: still refused."""
    from ddflow.api.guard_launch import guard_foreign_launch
    from ddflow.core.outcome import FAIL

    primary, tree = checkout
    monkeypatch.setattr(PATHS, "package_parent", lambda: tree)
    monkeypatch.setenv("PYTHONPATH", str(tree))
    monkeypatch.setattr(I, "repoint_shared_editable", lambda foreign, primary: False)
    monkeypatch.chdir(primary)
    assert guard_foreign_launch() == FAIL
    other = primary.parent / "other-lane"
    _git(primary, "worktree", "add", "-q", str(other), "-b", "other")
    monkeypatch.chdir(other)
    assert guard_foreign_launch() == FAIL


def test_a_ddflow_named_tree_on_a_branch_in_the_temp_dir_is_still_foreign(
    checkout, monkeypatch, tmp_path
):
    """A lane's tree checked out on its branch is not scratch however it is named or placed:
    scratch trees are detached (`git worktree add /tmp/ddflow-x <lane-branch>` is not one)."""
    primary, _tree = checkout
    systmp = tmp_path / "systmp"
    systmp.mkdir()
    lane = systmp / "ddflow-lane-b"
    _git(primary, "worktree", "add", "-q", str(lane), "-b", "lane-b")
    monkeypatch.setattr(I, "SYSTEM_TEMP_DIRS", (systmp.resolve(),))
    monkeypatch.setattr(PATHS, "package_parent", lane.resolve)
    assert I.foreign_launch_root() is not None


def test_a_hand_made_detached_tree_named_like_a_generic_scritch_is_still_foreign(
    checkout, monkeypatch, tmp_path
):
    """A detached worktree directly in the temp dir under a generic ``ddflow-`` name (not one
    of the prefixes ddflow's `scratch_tree` makes) is a lane's unmerged code checked out by
    hand, not ddflow's own throwaway scratch: detached alone is not unique to scratch trees,
    so it stays foreign."""
    primary, _tree = checkout
    systmp = tmp_path / "systmp"
    systmp.mkdir()
    lane = systmp / "ddflow-x"
    _git(primary, "worktree", "add", "-q", str(lane), "--detach")
    monkeypatch.setattr(I, "SYSTEM_TEMP_DIRS", (systmp.resolve(),))
    monkeypatch.setattr(PATHS, "package_parent", lane.resolve)
    assert I.foreign_launch_root() is not None


def test_the_pre_push_hooks_scratch_worktree_is_not_foreign(checkout, monkeypatch, tmp_path):
    """Beaedd9d7a8: scripts/ci/pre-push runs the suite in a detached worktree made with
    ``mktemp -d /tmp/ddflow-prepush.XXXXXX``; every ddflow the tests start there was refused as
    another lane's tree. A tree made the way the hook makes it is ddflow's own scratch."""
    primary, _tree = checkout
    systmp = tmp_path / "systmp"
    systmp.mkdir()
    scratch = systmp / "ddflow-prepush.abc123"
    _git(primary, "worktree", "add", "-q", "--detach", str(scratch), "HEAD")
    monkeypatch.setattr(I, "SYSTEM_TEMP_DIRS", (systmp.resolve(),))
    monkeypatch.setattr(PATHS, "package_parent", scratch.resolve)
    assert I.foreign_launch_root() is None


def test_a_pre_push_named_tree_on_a_branch_or_elsewhere_is_still_foreign(
    checkout, monkeypatch, tmp_path
):
    """The ``ddflow-prepush.`` exemption keeps the scratch checks: a branch checkout, or a
    tree outside the temp dirs, under that name is a lane's code and stays foreign."""
    primary, _tree = checkout
    systmp = tmp_path / "systmp"
    systmp.mkdir()
    monkeypatch.setattr(I, "SYSTEM_TEMP_DIRS", (systmp.resolve(),))
    on_branch = systmp / "ddflow-prepush.branch"
    _git(primary, "worktree", "add", "-q", str(on_branch), "-b", "lane-p")
    monkeypatch.setattr(PATHS, "package_parent", on_branch.resolve)
    assert I.foreign_launch_root() is not None
    elsewhere = tmp_path / "lanes" / "ddflow-prepush.abc123"
    elsewhere.parent.mkdir()
    _git(primary, "worktree", "add", "-q", "--detach", str(elsewhere), "HEAD")
    monkeypatch.setattr(PATHS, "package_parent", elsewhere.resolve)
    assert I.foreign_launch_root() is not None


def test_a_symlink_named_like_a_scratch_tree_is_still_foreign(checkout, monkeypatch, tmp_path):
    _primary, tree = checkout
    systmp = tmp_path / "systmp"
    systmp.mkdir()
    cover = systmp / "ddflow-cover"
    cover.symlink_to(tree)
    monkeypatch.setattr(I, "SYSTEM_TEMP_DIRS", (systmp.resolve(),))
    monkeypatch.setattr(PATHS, "package_parent", lambda: cover)
    assert I.foreign_launch_root() is not None


def test_a_forged_git_directory_inside_a_lane_does_not_leave_the_family(
    checkout, monkeypatch, capsys
):
    """A directory with an empty `.git` made inside the primary (or a lane) is not a sandbox
    repository: standing in it with PYTHONPATH naming a lane is still a foreign launch."""
    from ddflow.api.guard_launch import guard_foreign_launch
    from ddflow.core.outcome import FAIL

    primary, tree = checkout
    nest = primary / "nest"
    (nest / ".git").mkdir(parents=True)
    monkeypatch.setattr(PATHS, "package_parent", lambda: tree)
    monkeypatch.setenv("PYTHONPATH", str(tree))
    monkeypatch.setattr(I, "repoint_shared_editable", lambda foreign, primary: False)
    monkeypatch.chdir(nest)
    assert guard_foreign_launch() == FAIL


def test_a_sandbox_in_the_projects_temp_folder_is_outside_the_family(checkout, monkeypatch, capsys):
    """B585df26eb1: the lane temp folder lives at `<primary>/.ddflow/local/tmp/<lane>`, so a
    pytest sandbox (and the `ddflow init` child it runs) stands INSIDE the primary checkout.
    That is scratch space, not a lane: the tree a launcher named on PYTHONPATH there is the
    deliberate code under test (pins regenerate from a linked worktree), not a foreign launch,
    and must not be refused as one nor reset the shared install."""
    from ddflow.api.guard_launch import guard_foreign_launch
    from ddflow.core.outcome import OK

    primary, tree = checkout
    monkeypatch.setattr(PATHS, "package_parent", lambda: tree)
    monkeypatch.setenv("PYTHONPATH", str(tree))
    monkeypatch.setattr(I, "repoint_shared_editable", lambda foreign, primary: pytest.fail("reset"))
    tail = Path(".ddflow/local/tmp/lane-x/pytest-of-u/pytest-0/proj")
    box = primary / tail
    box.mkdir(parents=True)
    _git(box, "init", "-q", "-b", "main")
    monkeypatch.chdir(box)
    assert guard_foreign_launch() == OK
    assert capsys.readouterr().err == ""


def test_a_sandbox_in_an_explicit_project_tmp_root_is_outside_the_family(
    checkout, monkeypatch, capsys
):
    from ddflow.api.guard_launch import guard_foreign_launch
    from ddflow.core.outcome import OK

    primary, tree = checkout
    (primary / ".ddflow").mkdir(exist_ok=True)
    (primary / ".ddflow" / "config.toml").write_text(
        '[tmp]\nroot = ".ddflow/local/msg"\n', encoding="utf-8"
    )
    monkeypatch.setattr(PATHS, "package_parent", lambda: tree)
    monkeypatch.setenv("PYTHONPATH", str(tree))
    monkeypatch.setattr(I, "repoint_shared_editable", lambda foreign, primary: pytest.fail("reset"))
    tail = Path(".ddflow/local/msg/lane-x/pytest-of-u/pytest-0/proj")
    box = primary / tail
    box.mkdir(parents=True)
    _git(box, "init", "-q", "-b", "main")
    monkeypatch.chdir(box)
    assert guard_foreign_launch() == OK
    assert capsys.readouterr().err == ""


def test_canonical_and_custom_roots_are_both_scratch_space(checkout):
    primary, _tree = checkout
    canonical = primary / ".ddflow" / "local" / "tmp" / "lane"
    custom = primary / ".ddflow" / "local" / "msg" / "lane"
    assert I.in_checkout_family(canonical, primary) is False
    assert I.in_checkout_family(custom, primary, custom.parent) is False


@pytest.mark.parametrize("custom", [".", ".."])
def test_an_ancestor_custom_root_never_excuses_the_checkout(checkout, custom):
    primary, _tree = checkout
    root = (primary / custom).resolve()
    assert I.in_checkout_family(primary, primary, root) is True


def test_a_custom_root_never_excuses_a_linked_worktree(checkout, monkeypatch, tmp_path):
    primary, tree = checkout
    root = tmp_path / "scratch"
    assert I.in_checkout_family(tree, primary, root) is True
    other = primary.parent / "other-lane"
    _git(primary, "worktree", "add", "-q", str(other), "-b", "other")
    assert I.in_checkout_family(other, primary, root) is True


def test_a_custom_root_containing_linked_worktrees_never_excuses_them(checkout, tmp_path):
    primary, _tree = checkout
    root = tmp_path / "scratch"
    root.mkdir()
    lane = root / "lane1"
    _git(primary, "worktree", "add", "-q", str(lane), "-b", "lane1")
    assert I.in_checkout_family(lane, primary, root) is True


def test_the_projects_other_local_folders_do_not_leave_the_family(checkout, monkeypatch):
    """Only the temp folder is scratch: a directory elsewhere under `.ddflow/local` (or a
    folder merely NAMED tmp elsewhere in the checkout) is still the checkout's own."""
    from ddflow.api.guard_launch import guard_foreign_launch
    from ddflow.core.outcome import FAIL

    primary, tree = checkout
    monkeypatch.setattr(PATHS, "package_parent", lambda: tree)
    monkeypatch.setenv("PYTHONPATH", str(tree))
    monkeypatch.setattr(I, "repoint_shared_editable", lambda foreign, primary: False)
    for rel in (
        ".ddflow/local/work/x",
        "tmp/x",
        ".ddflow/tmp/x",
        "local/tmp/x",
        "nest/.ddflow/local/tmp/x",
    ):
        d = primary / rel
        d.mkdir(parents=True)
        monkeypatch.chdir(d)
        assert guard_foreign_launch() == FAIL, rel


def test_the_refusal_says_the_install_was_reset_only_when_it_was(checkout, monkeypatch, capsys):
    """B585df26eb1: 'the shared editable install was reset' on a call that changed nothing
    sent lanes hunting a rewrite that never happened. It is said when files were rewritten;
    otherwise the refusal names what to do instead."""
    from ddflow.api.guard_launch import guard_foreign_launch
    from ddflow.core.outcome import FAIL

    primary, tree = checkout
    monkeypatch.setattr(PATHS, "package_parent", lambda: tree)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.chdir(primary)
    monkeypatch.setattr(I, "repoint_shared_editable", lambda foreign, primary: False)
    assert guard_foreign_launch() == FAIL
    quiet = capsys.readouterr().err
    assert "imported from the linked worktree" in quiet
    assert "was reset" not in quiet
    monkeypatch.setattr(I, "repoint_shared_editable", lambda foreign, primary: True)
    assert guard_foreign_launch() == FAIL
    assert "was reset" in capsys.readouterr().err


def test_a_scratch_tree_under_the_projects_configured_tmp_root_is_not_foreign(
    checkout, monkeypatch, tmp_path
):
    """B-custom-tmp-foreign-scratch: a nested command has its own TMPDIR (so no scope names the
    configured root) and the tree sits in `<project>/<custom root>/<lane>/`: the project's
    `[tmp].root` still says it is ddflow's own scratch, not another lane's code."""
    primary, _tree = checkout
    monkeypatch.delenv("DDFLOW_TMP_ROOT", raising=False)
    (primary / ".ddflow").mkdir()
    (primary / ".ddflow" / "config.toml").write_text('[tmp]\nroot = ".ddflow/local/tmp-custom"\n')
    lane = primary / ".ddflow" / "local" / "tmp-custom" / "lane"
    lane.mkdir(parents=True)
    scratch = lane / "ddflow-ci.case"
    _git(primary, "worktree", "add", "-q", str(scratch), "--detach")
    nested = tmp_path / "nested-tmp"
    nested.mkdir()
    monkeypatch.setenv("TMPDIR", str(nested))
    monkeypatch.setattr(I, "SYSTEM_TEMP_DIRS", (tmp_path / "elsewhere",))
    monkeypatch.setattr(PATHS, "package_parent", scratch.resolve)
    assert I.foreign_launch_root() is None


def test_a_scratch_named_tree_outside_the_configured_tmp_root_is_still_foreign(
    checkout, monkeypatch, tmp_path
):
    primary, _tree = checkout
    (primary / ".ddflow").mkdir()
    (primary / ".ddflow" / "config.toml").write_text('[tmp]\nroot = ".ddflow/local/tmp-custom"\n')
    other = primary / ".ddflow" / "local" / "tmp-other" / "lane"
    other.mkdir(parents=True)
    scratch = other / "ddflow-ci.case"
    _git(primary, "worktree", "add", "-q", str(scratch), "--detach")
    monkeypatch.setattr(I, "SYSTEM_TEMP_DIRS", (tmp_path / "elsewhere",))
    monkeypatch.setattr(PATHS, "package_parent", scratch.resolve)
    assert I.foreign_launch_root() is not None


def _scratch_under_custom_root(primary, monkeypatch, tmp_path, config_text):
    (primary / ".ddflow").mkdir()
    (primary / ".ddflow" / "config.toml").write_text(config_text)
    lane = primary / ".ddflow" / "local" / "tmp-custom" / "lane"
    lane.mkdir(parents=True)
    scratch = lane / "ddflow-ci.case"
    _git(primary, "worktree", "add", "-q", str(scratch), "--detach")
    monkeypatch.setattr(I, "SYSTEM_TEMP_DIRS", (tmp_path / "elsewhere",))
    monkeypatch.setattr(PATHS, "package_parent", scratch.resolve)


def test_a_malformed_tmp_configuration_leaves_a_scratch_named_tree_foreign(
    checkout, monkeypatch, tmp_path
):
    """A configuration fault must never excuse a tree: refuse, never excuse, on a doubt."""
    primary, _tree = checkout
    _scratch_under_custom_root(primary, monkeypatch, tmp_path, "[tmp\nroot = ")
    assert I.foreign_launch_root() is not None


def test_a_tmp_root_that_cannot_be_resolved_leaves_a_scratch_named_tree_foreign(
    checkout, monkeypatch, tmp_path
):
    primary, _tree = checkout
    monkeypatch.delenv("DDFLOW_TMP_ROOT", raising=False)
    _scratch_under_custom_root(
        primary, monkeypatch, tmp_path, '[tmp]\nroot = ".ddflow/local/tmp-custom"\n'
    )
    assert I.foreign_launch_root() is None  # the valid configuration excuses it ...

    def loop(*_a):
        raise RuntimeError("Symlink loop")

    monkeypatch.setattr(I.tmproot, "shared_root", loop)
    assert I.foreign_launch_root() is not None  # ... and a resolution fault does not


def test_a_custom_root_equal_to_the_checkout_or_with_unlistable_worktrees_excuses_nothing(
    checkout, monkeypatch
):
    primary, _tree = checkout
    sub = primary / "sub"
    sub.mkdir(exist_ok=True)
    assert I.in_checkout_family(sub, primary, primary) is True
    assert I.in_checkout_family(primary, primary, primary) is True  # the root itself

    def boom(*_a, **_k):
        raise RuntimeError("git unavailable")

    monkeypatch.setattr(I, "list_worktrees", boom)
    root = primary / ".ddflow" / "lanes"
    lane = root / "lane1"
    lane.mkdir(parents=True)
    assert I.in_checkout_family(lane, primary, root) is True


def test_a_fixture_under_an_external_or_ancestor_root_is_outside_the_family(checkout, tmp_path):
    primary, _tree = checkout
    fixture = tmp_path / "scratch" / "lane" / "proj"
    fixture.mkdir(parents=True)
    _git(fixture, "init", "-q", "-b", "main")
    assert I.in_checkout_family(fixture, primary, tmp_path / "scratch") is False
    sibling = primary.parent / "sibling-repo"
    sibling.mkdir()
    _git(sibling, "init", "-q", "-b", "main")
    assert I.in_checkout_family(sibling, primary, primary.parent) is False


def test_an_in_checkout_custom_root_holding_a_linked_worktree_never_excuses_it(checkout):
    primary, _tree = checkout
    root = primary / ".ddflow" / "lanes"
    root.mkdir(parents=True)
    lane = root / "lane1"
    _git(primary, "worktree", "add", "-q", str(lane), "-b", "lane-in-root")
    assert I.in_checkout_family(lane, primary, root) is True
    plain = root / "scratch-dir"
    plain.mkdir()
    assert I.in_checkout_family(plain, primary, root) is True  # the root holds a lane: no excuse
