"""A member search that cannot decide says which probe could not be built or run, why, and what
to do next; the prefix chain (always buildable) is probed first."""
# ruff: noqa: F811 -- the fixtures are imported, then named as parameters

from __future__ import annotations

from pathlib import Path

from test_member_probe import (
    FAILING,
    broken_when,
    find,
    git,
    merge,
    range_of,
    repo,  # noqa: F401 -- fixtures of the head file
)

from ddflow.services.ci import member_probe as MP


def chain(repo: Path, n: int) -> tuple[str, list[MP.Member]]:
    """``n`` changes that each rewrite the same line: only a prefix of them can be built."""
    base = git(repo, "rev-parse", "HEAD")
    members = [
        MP.Member(f"item{i}", merge(repo, f"item{i}", {"chain.txt": f"{i}\n"}))
        for i in range(1, n + 1)
    ]
    return base, members


def from_change(k: int, seen: list | None = None):
    def run(tree: Path, ids: list[str]) -> bool | None:
        f = tree / "chain.txt"
        level = int(f.read_text()) if f.is_file() else 0
        if seen is not None:
            seen.append(level)
        return level < k

    return run


def test_an_undecided_search_names_the_probe_that_could_not_be_built_and_why(repo):
    base, members = chain(repo, 6)
    got = find(repo, base, members, from_change(3))
    assert got.state == MP.UNDECIDED
    assert (got.culprits, got.cleared) == ((), ())
    assert got.suspects == tuple(m.name for m in members)
    assert "could not be built" in got.why
    assert "conflicts in chain.txt" in got.why
    assert "prefixes turn from passing to failing at item3" in got.why
    assert "Next:" in got.why
    blocked = [p for p in got.probes_run if p.outcome == "unbuildable"]
    assert blocked and all(p.reason and p.subset for p in blocked)


def test_a_subset_that_could_not_be_run_says_so_with_the_runners_reason(repo):
    base, members = range_of(repo, 4)

    def run(tree: Path, ids: list[str]) -> bool | None:
        held = [i for i in (1, 2, 3, 4) if (tree / f"m{i}.txt").is_file()]
        if held and held != list(range(1, held[-1] + 1)):  # not a prefix of the range
            run.why = "the machine was too busy"
            return None
        return not (tree / "m3.txt").is_file()

    run.why = ""
    got = find(repo, base, members, run)
    assert got.state == MP.UNDECIDED
    assert "could not be run" in got.why
    assert "the machine was too busy" in got.why
    assert "prefixes turn from passing to failing at item3" in got.why


def test_the_prefix_chain_finds_a_lone_culprit_without_building_other_subsets(repo):
    base, members = range_of(repo, 8)
    got = find(repo, base, members, broken_when("m5.txt"))
    assert got.state == MP.FOUND
    assert got.culprits == ("item5",)
    # apart from the culprit alone and everything but it, only prefixes were probed
    names = [m.name for m in members]
    other = [
        p.subset
        for p in got.probes_run
        if list(p.subset) != names[: len(p.subset)]
        and p.subset not in (("item5",), tuple(n for n in names if n != "item5"))
    ]
    assert other == []


def test_the_report_is_bounded_and_keeps_the_next_step(repo):
    base, members = chain(repo, 24)
    got = find(repo, base, members, from_change(7), report_chars=600)
    assert got.state == MP.UNDECIDED
    assert len(got.why) <= 600
    assert "prefixes turn from passing to failing at item7" in got.why
    assert "Next:" in got.why


def test_a_search_that_could_not_run_at_all_gives_the_reason(repo):
    base, members = range_of(repo, 3)

    def run(tree: Path, ids: list[str]) -> bool | None:
        run.why = "the runner could not start"
        return None

    got = find(repo, base, members, run)
    assert got.state == MP.UNAVAILABLE
    assert "the runner could not start" in got.why


def test_the_default_runner_says_why_it_could_not_tell(repo):
    run = MP.command_runner("make test", None)
    assert run(repo, FAILING) is None
    assert "no test runner" in run.why


def _conflicting_merges(repo: Path, n: int) -> list:
    """A shell suite (nothing here is Python) that fails from the second change on, and ``n``
    merges that each rewrite the same line, awaiting the deferred run."""
    from ddflow.services import deferred as D

    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(
        '[gate.unit_tests]\ncommand = "sh suite.sh"\n\n'
        '[test_runner]\nkind = "custom"\nmatch = \'suite\\.sh\'\nresult_format = "tap"\n'
        'narrow_command = "{command} {ids}"\nunlimited_failures = "--all"\n\n'
        "[ci]\nfull_suite_interval_s = 60\n",
        "utf-8",
    )
    (repo / "suite.sh").write_text(
        'if [ "$(cat chain.txt 2>/dev/null || echo 0)" -ge 2 ]; then\n'
        "  echo 'not ok 1 - broken'; exit 1\nfi\necho 'ok 1 - broken'\n",
        "utf-8",
    )
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "suite")
    store = D.Store(repo / ".ddflow" / "local" / "deferred.json")
    shas = []
    for i in range(1, n + 1):
        shas.append(merge(repo, f"item{i}", {"chain.txt": f"{i}\n"}))
        store.add(D.Request(f"item{i}", shas[-1], float(i)))
    return shas


def test_the_deferred_run_decides_among_merges_no_search_could_build(repo):
    """Four merges that edit one line: no combination of them can be built, and the search by
    combinations left all four waiting. Main's own commits need no building (B29e239b4b5)."""
    from ddflow.api import cirun
    from ddflow.api._base import _load

    _conflicting_merges(repo, 4)
    out = cirun.deferred(repo, run=True)
    assert out.data["state"] == "failed", out.data
    assert out.data["items"] == {
        "item1": "passed", "item2": "failed", "item3": "awaiting", "item4": "awaiting",
    }  # fmt: skip
    (bug,) = _load(repo, "")[2].bugs.values()
    assert "suspects: item2" in bug.title


def test_the_deferred_run_reports_and_files_what_stopped_the_search(repo):
    from ddflow.api import cirun
    from ddflow.api._base import _load

    _conflicting_merges(repo, 4)
    with (repo / ".ddflow" / "config.toml").open("a", encoding="utf-8") as f:
        f.write("full_suite_probe_max = 1\n")
    out = cirun.deferred(repo, run=True)
    assert set(out.data["items"].values()) == {"awaiting"}
    assert "1 test runs are spent" in out.data["why"]
    (bug,) = _load(repo, "")[2].bugs.values()
    assert "1 test runs are spent" in bug.found_evidence
    # a later run adds its sighting to the same bug, with what stopped that search
    from ddflow.services import deferred as D

    D.Store(repo / ".ddflow" / "local" / "deferred.json")._change(
        lambda data: {k: v for k, v in data.items() if k == "requests"}
    )
    cirun.deferred(repo, run=True)
    (bug,) = _load(repo, "")[2].bugs.values()
    assert "1 test runs are spent" in bug.found_evidence


def test_the_next_step_speaks_of_blocked_probes_only_when_there_are_some(repo):
    base, members = range_of(repo, 3)
    got = find(repo, base, members, lambda tree, ids: True)  # nothing fails: a flake
    assert got.state == MP.NOT_REPRODUCIBLE
    assert "blocked" not in got.why
    assert "Next:" in got.why and "flaky" in got.why


def test_a_small_bound_still_ends_with_a_whole_next_step(repo):
    base, members = chain(repo, 6)
    got = find(repo, base, members, from_change(3), report_chars=100)
    assert got.state == MP.UNDECIDED
    assert len(got.why) <= 100
    assert "item3" in got.why
    assert got.why.endswith("`ddflow ci deferred --run`.")


def test_the_lead_does_not_claim_to_be_the_first_failure(repo):
    base, members = chain(repo, 6)
    got = find(repo, base, members, from_change(3))
    assert "first failing prefix" not in got.why
    assert "a later fix can hide an earlier failure" in got.why


def test_a_capped_search_is_told_to_raise_the_cap_not_that_it_is_flaky(repo):
    base, members = range_of(repo, 3)
    got = find(repo, base, members, broken_when("m2.txt"), max_probes=3)
    assert got.state == MP.CAP
    assert "[ci].full_suite_probe_max" in got.why
    assert "flaky" not in got.why


def test_a_conflicting_path_with_a_space_is_named_whole(repo):
    base = git(repo, "rev-parse", "HEAD")
    members = [
        MP.Member(f"item{i}", merge(repo, f"item{i}", {"my file.txt": f"{i}\n"})) for i in (1, 2)
    ]

    def run(tree: Path, ids: list[str]) -> bool | None:
        f = tree / "my file.txt"
        return not (f.is_file() and f.read_text() == "2\n")

    got = find(repo, base, members, run)
    assert "conflicts in my file.txt" in got.why
