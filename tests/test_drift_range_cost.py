"""What a range of commits changed is found with a few git calls, however many merges it holds
(Bc1a9604023: three to six for each merge, so the claim of a month-old task took five minutes), and
the answer is that of the rule asked commit by commit."""

from __future__ import annotations

import random
from pathlib import Path

import pytest
from helpers import git, git_proc

from ddflow.services import drift as D

# -- the rule as it was, a git process for each question (services/drift.py at 8e5722129b)


def _negative_refs(rng: tuple[str, ...]) -> tuple[str, ...]:
    """The excluded base/tree refs from a git revision range (e.g. ``HEAD`` in ``HEAD..main``)."""
    refs: list[str] = []
    for arg in rng:
        ref = ""
        if arg.startswith("^"):
            ref = arg[1:]
        elif ".." in arg and "..." not in arg:
            ref = arg.split("..", 1)[0] or "HEAD"
        if ref and ref not in refs:
            refs.append(ref)
    return tuple(refs)


def _merge_base(tree: Path, a: str, b: str) -> str | None:
    mb = D.git(tree, "merge-base", a, b)
    if mb.ok:
        return mb.out.strip()
    return "" if mb.code == 1 else None


def _diff_names(tree: Path, a: str, b: str) -> set[str] | None:
    d = D.git(tree, "-c", "core.quotepath=off", "diff", "--no-renames", "--name-only", a, b)
    return set(d.out.splitlines()) if d.ok else None


def _filter_by_parents(
    tree: Path,
    sha: str,
    p1: str,
    parents_rest: tuple[str, ...],
    neg: str,
    keep: set[str],
    neg_diff: set[str] | None = None,
) -> set[str] | None:
    out = set(keep)
    for p2 in parents_rest:
        base_sha = _merge_base(tree, neg, p2)
        if base_sha is None:
            return None
        if not base_sha or base_sha == p1:
            continue
        changed = _diff_names(tree, base_sha, sha)
        if changed is None:
            return None
        if neg_diff is not None and base_sha == p2:
            # Both p1 and p2 are already in neg: only keep paths that actually differ from neg.
            changed &= neg_diff
        out &= changed
        if not out:
            return set()
    return out


def _merge_paths(
    tree: Path,
    sha: str,
    parents: tuple[str, ...],
    paths: tuple[str, ...],
    neg_refs: tuple[str, ...],
) -> tuple[str, ...] | None:
    """Filter out paths on a merge commit that only echo changes already reachable from
    ``neg_refs`` (e.g. a side-branch sync merge importing base commits already in HEAD), while
    preserving genuinely new base changes and merge conflict-resolution edits."""
    p1 = parents[0]
    keep = set(paths)
    for neg in neg_refs:
        anc = D.git(tree, "merge-base", "--is-ancestor", p1, neg)
        if not anc.ok and anc.code != 1:
            return None
        neg_diff: set[str] | None = None
        if anc.ok:
            neg_diff = _diff_names(tree, neg, sha)
            if neg_diff is None:
                return None
        base_keep = _filter_by_parents(tree, sha, p1, parents[1:], neg, keep, neg_diff)
        if base_keep is None:
            return None
        if anc.ok:
            assert neg_diff is not None
            competing: set[str] = set()
            for p2 in parents[1:]:
                mb_12 = _merge_base(tree, p1, p2)
                if mb_12 is None:
                    return None
                if mb_12:
                    p1_changed = _diff_names(tree, mb_12, p1)
                    if p1_changed is None:
                        return None
                    competing |= p1_changed & neg_diff
            keep &= base_keep | competing
        else:
            keep = base_keep
        if not keep:
            return ()
    return tuple(p for p in paths if p in keep)


def _commits(tree: Path, *rng: str) -> tuple[D.Commit, ...] | None:
    # A merge lists the paths it brought (against its first parent), not nothing,
    # excluding echoes of changes already reachable from the range's negative refs.
    r = D.git(tree, "-c", "core.quotepath=off", "log", "--diff-merges=first-parent", "--no-renames", "--name-only",
            "--format=%x01%H%x1f%P%x1f%s", *rng)  # fmt: skip
    if not r.ok:
        return None
    seen: dict[str, tuple[str, list[str]]] = {}
    parents_of: dict[str, tuple[str, ...]] = {}
    for chunk in r.out.split("\x01"):
        if not chunk.strip():
            continue
        head, _, rest = chunk.partition("\n")
        sha, _, tail = head.partition("\x1f")
        parents_raw, _, subject = tail.partition("\x1f")
        parents_of.setdefault(sha, tuple(parents_raw.split()))
        paths = seen.setdefault(sha, (subject, []))[1]
        paths.extend(p for p in rest.splitlines() if p and p not in paths)
    neg_refs = _negative_refs(rng)
    out: list[D.Commit] = []
    for sha, (subj, ps) in seen.items():
        paths = tuple(ps)
        parents = parents_of[sha]
        if len(parents) > 1 and neg_refs and paths:
            filtered = _merge_paths(tree, sha, parents, paths, neg_refs)
            if filtered is None:
                return None
            paths = filtered
        out.append(D.Commit(sha, subj, paths))
    return tuple(out)


# --


FILES = ["x.py", "y.py", "d/z.py", "d/ü w.py"]


def _write(repo, rnd: random.Random) -> None:
    path = repo / rnd.choice(FILES)
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"{rnd.randrange(6)}\n")
    git(repo, "add", "-A")


def _history(repo, seed: int, steps: int = 34) -> list[str]:
    """Random commits and merges on three branches: both ways, of three heads, a conflict taken from
    either side, an edit made in the merge, and a side that holds the other's head already."""
    rnd = random.Random(seed)
    branches = ["main", "a", "b"]
    for name in branches[1:]:
        git(repo, "branch", name)
    for n in range(steps):
        git(repo, "checkout", "-q", rnd.choice(branches))
        if rnd.random() < 0.55:
            others = branches if rnd.random() < 0.1 else [rnd.choice(branches)]
            side = rnd.choice(["ours", "theirs"])
            git_proc(repo, "merge", "-q", "--no-ff", "-X", side, "-m", f"m{n}", *others)
            if git(repo, "status", "--porcelain", "-uno"):  # three heads that conflict
                git(repo, "reset", "-q", "--merge")
            elif rnd.random() < 0.3 and " " in git(repo, "show", "-s", "--format=%P", "HEAD"):
                _write(repo, rnd)
                git(repo, "commit", "-q", "--amend", "--allow-empty", "-m", f"m{n} edited")
        else:
            _write(repo, rnd)
            git(repo, "commit", "-q", "--allow-empty", "-m", f"c{n}")
    return branches


@pytest.mark.parametrize("seed", range(40))
def test_the_answer_is_the_one_of_the_rule(repo, seed):
    branches = _history(repo, seed)
    every = git(repo, "rev-list", "--all").split()
    rnd = random.Random(seed)
    pairs = [(x, y) for x in branches for y in branches if x != y]
    pairs += [tuple(rnd.sample(every, 2)) for _ in range(4)]
    for neg, tip in pairs:
        got = D._commits(repo, f"{neg}..{tip}")
        assert got is not None and got == _commits(repo, f"{neg}..{tip}"), (neg, tip)
    # as the drift check asks: what the base gained since a commit, without what the tree has
    for tip, since, head in [
        ("main", "a", "b"),
        ("a", "b", "main"),
        *(rnd.sample(every, 3) for _ in range(4)),
    ]:
        rng = (tip, f"^{since}", f"^{head}")
        got = D._commits(repo, *rng)
        assert got is not None and got == _commits(repo, *rng), rng


@pytest.mark.parametrize("seed", range(12))
def test_ranges_asked_together_are_each_cleared(repo, seed):
    """Two ranges with tips of their own, and one beside a ``...``, which leaves out no side."""
    _history(repo, seed)
    rnd = random.Random(seed)
    every = git(repo, "rev-list", "--all").split()
    for _ in range(8):
        a, b, c, d = rnd.sample(every, 4)
        for rng in [(f"{a}..{b}", f"{c}..{d}"), (f"{a}..{b}", f"{c}...{d}"), (f"{a}...{b}",)]:
            got = D._commits(repo, *rng)
            assert got is not None and got == _commits(repo, *rng), rng


def test_a_side_without_a_tip_lists_nothing(repo):
    """git adds no HEAD to a lone ``^X``: no merge is listed, so nothing is cleared."""
    _merges(repo, 2)
    assert D._commits(repo, "^main~1") == _commits(repo, "^main~1") == ()


def test_a_conflict_solved_as_the_other_side_solved_it_brings_nothing(repo):
    """Two old commits merged again, elsewhere: what differs from both but not from ``neg`` is there."""
    for name, text in (("a", "1\n"), ("b", "2\n")):
        git(repo, "checkout", "-q", "-b", name, "main")
        (repo / "x.py").write_text(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", name)
    git(repo, "branch", "again", "a")
    for branch, text, more in (("a", "3\n", ""), ("again", "3\n", "new.py")):
        git(repo, "checkout", "-q", branch)
        git_proc(repo, "merge", "-q", "--no-ff", "b")
        (repo / "x.py").write_text(text)
        if more:
            (repo / more).write_text("1\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", f"solved on {branch}")
    (merge,) = D._commits(repo, "a..again")
    assert merge.paths == ("new.py",) and (merge,) == _commits(repo, "a..again")


@pytest.mark.parametrize("seed", range(4))
def test_asked_for_some_files_it_finds_the_same_commits(repo, seed):
    _history(repo, seed)
    first = git(repo, "rev-list", "--max-parents=0", "main").split()[0]
    for globs in (["x.py"], ["d/**"], ["none.py"]):
        every, touching = D.commits_touching(repo, first, "main", globs)
        whole = D._commits(repo, f"{first}..main")
        assert [c.sha for c in every] == [c.sha for c in whole]
        assert touching == tuple(c for c in whole if D._touches(c, globs))


def _merges(repo, n: int) -> None:
    for i in range(n):
        git(repo, "checkout", "-q", "-b", f"t{i}", "main")
        (repo / f"f{i % 3}.py").write_text(f"{n} {i}\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", f"c{i}")
        git(repo, "checkout", "-q", "main")
        git(repo, "merge", "-q", "--no-ff", "-m", f"m{i}", f"t{i}")


def test_many_merges_cost_no_more_git_calls_than_a_few(repo, monkeypatch):
    first = git(repo, "rev-parse", "main")
    calls = []
    real = D.git
    monkeypatch.setattr(D, "git", lambda *a, **k: calls.append(a[1:]) or real(*a, **k))
    counts = []
    for more in (4, 16):
        _merges(repo, more) if more == 4 else _more(repo, more)
        calls.clear()
        _every, touching = D.commits_touching(repo, first, "main", ["f1.py"])
        assert touching
        counts.append(len(calls))
    assert counts[0] == counts[1] <= 5, counts


@pytest.mark.parametrize("seed", range(6))
def test_only_a_branch_older_than_the_range_costs_a_call_of_its_own(repo, monkeypatch, seed):
    """Conflicts, echoes, edits in a merge and merges of three heads: the rest is a fixed number."""
    branches = _history(repo, seed, steps=50)
    calls = []
    real = D.git
    monkeypatch.setattr(D, "git", lambda *a, **k: calls.append(a[1:]) or real(*a, **k))
    for neg in branches:
        for tip in branches:
            calls.clear()
            D._commits(repo, f"{neg}..{tip}")
            own = [c for c in calls if c[0] == "merge-base"]
            assert len(calls) - len(own) <= 4 and len(own) == len(set(own)), calls
            at = git(repo, "rev-parse", neg)
            for _name, one, other in own:
                assert _older(repo, one, at) or _older(repo, other, at), (neg, tip, one, other)


def _older(repo, sha: str, neg: str) -> bool:
    """Whether ``sha`` is in ``neg`` or forked off before it: ``neg`` is not among its ancestors."""
    code = git_proc(repo, "merge-base", "--is-ancestor", neg, sha).returncode
    assert code in (0, 1), "git could not say"
    return code == 1


def _more(repo, n: int) -> None:
    for name in git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/t*").split():
        git(repo, "branch", "-qD", name)
    _merges(repo, n)


def test_a_git_that_cannot_answer_is_no_answer(repo, monkeypatch):
    first = git(repo, "rev-parse", "main")
    _merges(repo, 3)
    real = D.git
    for broken in ("diff-tree", "rev-list"):
        monkeypatch.setattr(
            D,
            "git",
            lambda t, *a, broken=broken, **k: (
                real(t, "no-such") if broken in a else real(t, *a, **k)
            ),
        )
        assert D.commits_touching(repo, first, "main", ["f1.py"]) is None
