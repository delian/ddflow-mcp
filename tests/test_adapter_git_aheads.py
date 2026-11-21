"""`branch_aheads` (the by-name ahead counts) lives in the git adapter family, and
`infra.gitbatch` calls it rather than running git itself: its own `G.run` calls were two
`program git` sites in the interface census (tests/arch_baselines/arch_interfaces.txt)."""

from __future__ import annotations

from ddflow.adapters import git as G
from ddflow.adapters.fakes.git import TempRepo
from ddflow.adapters.git_aheads import branch_aheads
from ddflow.infra import gitbatch


def test_branch_aheads_counts_each_local_branch_by_name():
    t = TempRepo()
    G.run(t.path, "checkout", "-q", "-b", "feat")
    t.write("a.txt", "a\n")
    t.commit("a")
    t.write("b.txt", "b\n")
    t.commit("b")
    got = branch_aheads(t.path, "main")
    assert got == {"main": 0, "feat": 2}


def test_branch_aheads_resolves_a_base_with_a_paren_first():
    t = TempRepo()
    G.run(t.path, "checkout", "-q", "-b", "release)1")
    G.run(t.path, "checkout", "-q", "-b", "feat")
    t.write("a.txt", "a\n")
    t.commit("a")
    assert branch_aheads(t.path, "release)1")["feat"] == 1


def test_gitbatch_asks_git_through_the_adapter_only():
    """The census counts a `G.run` call as a git program site; gitbatch must make none."""
    import inspect

    src = inspect.getsource(gitbatch)
    assert "G.run(" not in src
    assert gitbatch.branch_aheads is branch_aheads
