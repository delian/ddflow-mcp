"""The rest of `test_member_probe`: split off to keep each test file under the size ratchet."""
# ruff: noqa: F811 -- the fixtures are imported, then named as parameters

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from test_member_probe import (
    FAILING,
    PYTEST,
    broken_when,
    commit,
    find,
    git,
    merge,
    range_of,
    repo,  # noqa: F401 -- fixtures of the head file
)

from ddflow.services.ci import member_probe as MP


def test_a_change_that_only_adds_the_passing_test_is_context_not_a_culprit(repo):
    from ddflow.api import bisect as API

    base = git(repo, "rev-parse", "HEAD")
    adds = merge(
        repo,
        "adds",
        {
            "tests/test_n.py": "def test_n():\n    assert not __import__('os').path.exists('bug.txt')\n"
        },
    )
    breaks = merge(repo, "breaks", {"bug.txt": "x\n"})
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider {{tests}}"
    out = API.bisect(repo, "tests/test_n.py::test_n", cmd, members=f"{base}..main")
    assert out.data["state"] == "found", out.data
    assert out.data["polluters"] == [breaks[:12]]
    assert out.data["context"] == [adds[:12]]
    assert out.data["cleared"] == []


def test_a_gate_setting_a_config_only_change_makes_is_read_from_that_tree(repo):
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, {".ddflow/config.toml": "[gates]\nscrub_env = []\n"}, "cfg")
    seen: list[object] = []

    def fake(gdef, tree, **kw):
        seen.append(kw.get("cfg"))
        return "passed", {}

    import ddflow.services.ci.member_probe as mp

    original = mp.G.run_command_gate
    mp.G.run_command_gate = fake
    try:
        run = MP.command_runner(f"{sys.executable} -m pytest -q", None)
        assert run(repo, FAILING) is True
    finally:
        mp.G.run_command_gate = original
    assert seen and seen[0] is not None
    assert base


def test_a_diverged_range_is_a_request_error_and_the_json_keeps_context(repo):
    from ddflow.api import bisect as API
    from ddflow.surfaces.declared import export as EX

    git(repo, "checkout", "-q", "-b", "side")
    side = commit(repo, {"side.txt": "x\n"}, "side")
    git(repo, "checkout", "-q", "main")
    commit(repo, {"main.txt": "x\n"}, "main")
    out = API.bisect(repo, FAILING[0], "pytest {tests}", members=f"main..{side}")
    assert out.exit == 1
    bisect = next(c for c in EX.COMMANDS if c.path == ("bisect",))
    assert "context" in bisect.payload


def test_two_independent_add_then_break_pairs_blame_only_the_breakers(repo):
    from ddflow.api import bisect as API

    def body(name: str) -> str:
        return (
            f"def test_{name}():\n    assert not __import__('os').path.exists('bug_{name}.txt')\n"
        )

    base = git(repo, "rev-parse", "HEAD")
    a = merge(repo, "add_a", {"tests/test_a.py": body("a")})
    b = merge(repo, "break_a", {"bug_a.txt": "x\n"})
    c = merge(repo, "add_c", {"tests/test_c.py": body("c")})
    d = merge(repo, "break_c", {"bug_c.txt": "x\n"})
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider {{tests}}"
    out = API.bisect(
        repo, "tests/test_a.py::test_a,tests/test_c.py::test_c", cmd, members=f"{base}..main"
    )
    assert out.data["state"] == "found", out.data
    assert sorted(out.data["polluters"]) == sorted([b[:12], d[:12]])
    assert sorted(out.data["context"]) == sorted([a[:12], c[:12]])


def test_a_change_that_adds_a_failing_test_stays_a_culprit_beside_a_breaker(repo):
    from ddflow.api import bisect as API

    base = git(repo, "rev-parse", "HEAD")
    commit(
        repo,
        {
            "tests/test_old.py": "def test_old():\n    assert not __import__('os').path.exists('bug.txt')\n"
        },
        "old",
    )
    base = git(repo, "rev-parse", "HEAD")
    adds_failing = merge(
        repo, "adds_failing", {"tests/test_new.py": "def test_new():\n    assert False\n"}
    )
    breaks = merge(repo, "breaks", {"bug.txt": "x\n"})
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider {{tests}}"
    out = API.bisect(
        repo,
        "tests/test_new.py::test_new,tests/test_old.py::test_old",
        cmd,
        members=f"{base}..main",
    )
    assert out.data["state"] == "found", out.data
    assert sorted(out.data["polluters"]) == sorted([adds_failing[:12], breaks[:12]])
    assert out.data["context"] == []


def test_a_change_that_adds_one_test_and_breaks_another_is_a_culprit(repo):
    from ddflow.api import bisect as API

    commit(
        repo,
        {
            "tests/test_old.py": "def test_old():\n    assert not __import__('os').path.exists('bug.txt')\n"
        },
        "old",
    )
    base = git(repo, "rev-parse", "HEAD")
    both = merge(
        repo, "both", {"tests/test_new.py": "def test_new():\n    pass\n", "bug.txt": "x\n"}
    )
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider {{tests}}"
    out = API.bisect(
        repo,
        "tests/test_new.py::test_new,tests/test_old.py::test_old",
        cmd,
        members=f"{base}..main",
    )
    assert out.data["polluters"] == [both[:12]]
    assert out.data["context"] == []


def test_the_cap_reached_while_telling_context_is_a_structured_answer(repo):
    base, members = range_of(repo, 5)
    run = broken_when("m1.txt", "m3.txt", "m4.txt")

    def smallest(**kw) -> int:
        low, high = 3, 60  # a larger cap never turns a found answer into a stop
        while low < high:
            mid = (low + high) // 2
            if find(repo, base, members, run, max_probes=mid, **kw).state == MP.FOUND:
                high = mid
            else:
                low = mid + 1
        return low

    search_only = smallest()
    with_context = smallest(present=lambda t, i: True)
    assert with_context > search_only  # the context check costs probes of its own
    short = find(repo, base, members, run, max_probes=search_only, present=lambda t, i: True)
    assert short.state == MP.CAP
    assert (short.culprits, short.cleared) == ((), ())
    assert short.suspects == tuple(m.name for m in members)


def test_a_git_error_is_not_reported_as_a_diverged_range(repo):
    base = git(repo, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="could not tell") as seen:
        MP.commit_members(repo, base, "0" * 40, {})
    assert not isinstance(seen.value, MP.RangeError)


def test_a_parameter_a_change_adds_makes_that_change_context(repo):
    from ddflow.api import bisect as API

    one = "import pytest\n\n@pytest.mark.parametrize('n', ['old'])\ndef test_p(n):\n    assert n\n"
    commit(repo, {"tests/test_p.py": one}, "one case")
    base = git(repo, "rev-parse", "HEAD")
    adds = merge(repo, "adds", {"tests/test_p.py": one.replace("['old']", "['old', 'new']")})
    broken = one.replace("['old']", "['old', 'new']").replace("assert n", "assert n[:2] != 'ne'")
    breaks = merge(repo, "breaks", {"tests/test_p.py": broken})
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider {{tests}}"
    out = API.bisect(repo, "tests/test_p.py::test_p[new]", cmd, members=f"{base}..main")
    assert out.data["state"] == "found", out.data
    assert out.data["polluters"] == [breaks[:12]]
    assert out.data["context"] == [adds[:12]]


def test_a_context_check_that_cannot_run_is_undecided_not_a_culprit(repo):
    base, members = range_of(repo, 3)
    lone = {"n": 0}

    def run(tree: Path, ids: list[str]) -> bool | None:
        has = [(tree / f"m{i}.txt").is_file() for i in (1, 2, 3)]
        if has == [True, False, False]:  # item1 alone: passes once, then cannot run
            lone["n"] += 1
            return True if lone["n"] == 1 else None
        return not (has[1] and has[2])

    got = find(repo, base, members, run, present=lambda t, i: (t / "m1.txt").is_file())
    assert got.state == MP.UNDECIDED
    assert (got.culprits, got.cleared) == ((), ())
    assert got.suspects == ("item1", "item2", "item3")


def test_a_new_failure_is_found_beside_one_that_failed_before_the_range(repo):
    from ddflow.api import bisect as API

    commit(
        repo,
        {
            "tests/test_old.py": "def test_old():\n    assert False\n",
            "tests/test_new.py": "def test_new():\n    assert not __import__('os').path.exists('bug.txt')\n",
        },
        "tests",
    )
    base = git(repo, "rev-parse", "HEAD")
    merge(repo, "harmless", {"a.txt": "x\n"})
    breaks = merge(repo, "breaks", {"bug.txt": "x\n"})
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider {{tests}}"
    out = API.bisect(
        repo,
        "tests/test_old.py::test_old,tests/test_new.py::test_new",
        cmd,
        members=f"{base}..main",
    )
    assert out.data["state"] == "found", out.data
    assert out.data["polluters"] == [breaks[:12]]


def test_a_parameter_text_elsewhere_in_the_file_is_not_the_case(repo):
    run = MP.command_present(f"{sys.executable} -m pytest -q -p no:cacheprovider", None)
    body = (
        "import pytest\n\n@pytest.mark.parametrize('n', [0])\ndef test_x(n):\n    assert n != 1\n"
    )
    (repo / "tests/test_x.py").write_text(body, encoding="utf-8")
    assert run(repo, ["tests/test_x.py::test_x[0]"]) is True
    assert run(repo, ["tests/test_x.py::test_x[1]"]) is False
    assert run(repo, ["tests/test_x.py::test_x"]) is True


@pytest.mark.parametrize("cmd", ["python -W error -m pytest -q", "python -X dev -m pytest"])
def test_python_options_before_pytest_still_pytest(cmd):
    assert PYTEST.recognizes(cmd) is True


def test_a_change_supplying_one_test_needed_for_another_failure_stays_a_culprit(repo):
    base, members = range_of(repo, 2)  # item1 supplies id_new and carries a latent defect

    def run(tree: Path, ids: list[str]) -> bool | None:
        both = (tree / "m1.txt").is_file() and (tree / "m2.txt").is_file()
        return not ("id_old" in ids and both)

    def present(tree: Path, ids: list[str]) -> bool:
        return ids != ["id_new"] or (tree / "m1.txt").is_file()

    got = MP.probe_members(repo, base, members, ["id_old", "id_new"], run, present=present)
    assert got.state == MP.FOUND
    assert got.culprits == ("item1", "item2")
    assert got.context == ()


def test_the_narrowing_runs_count_against_the_cap(repo):
    base, members = range_of(repo, 2)
    for cap in range(1, 9):
        calls: list[list[str]] = []

        def run(tree: Path, ids: list[str], calls=calls) -> bool | None:
            calls.append(list(ids))
            return not ("id_old" in ids or ((tree / "m1.txt").is_file() and "id_new" in ids))

        got = MP.probe_members(repo, base, members, ["id_old", "id_new"], run, max_probes=cap)
        assert len(calls) <= cap
        if len(calls) == cap:
            assert got.state in (MP.CAP, MP.FOUND)


def test_a_new_failure_that_fails_once_at_the_base_is_not_called_preexisting(repo):
    base, members = range_of(repo, 2)
    seen = {"new_at_base": 0}

    def run(tree: Path, ids: list[str]) -> bool | None:
        if ids == ["id_new"] and not (tree / "m1.txt").is_file():
            seen["new_at_base"] += 1
            return seen["new_at_base"] > 1  # fails once, then passes
        if "id_old" in ids and len(ids) == 1:
            return False  # the old failure: always
        return not ((tree / "m1.txt").is_file() and "id_new" in ids) and "id_old" not in ids

    got = MP.probe_members(repo, base, members, ["id_old", "id_new"], run)
    assert got.state == MP.NOT_REPRODUCIBLE
    assert (got.culprits, got.cleared) == ((), ())


def test_a_collection_that_did_not_finish_proves_nothing_absent(monkeypatch, repo):
    body = "import pytest\n\n@pytest.mark.parametrize('n', [0])\ndef test_x(n):\n    pass\n"
    (repo / "tests/test_x.py").write_text(body, encoding="utf-8")

    def broken(gdef, tree, **kw):
        kw["keep_output"]("INTERNALERROR half a listing\n")
        return "failed", {}

    monkeypatch.setattr(MP.G, "run_command_gate", broken)
    present = MP.command_present(f"{sys.executable} -m pytest", None)
    assert present(repo, ["tests/test_x.py::test_x[1]"]) is None


def test_the_exit_four_fallback_and_the_collection_take_from_the_same_cap(monkeypatch, repo):
    body = "import pytest\n\n@pytest.mark.parametrize('n', [0])\ndef test_x(n):\n    pass\n"
    (repo / "tests/test_x.py").write_text(body, encoding="utf-8")
    calls: list[str] = []

    def usage_error(gdef, tree, **kw):
        calls.append(gdef.command)
        return "failed", {"exit": 4}

    monkeypatch.setattr(MP.G, "run_command_gate", usage_error)
    budget = MP.Budget(1)
    run = MP.command_runner(f"{sys.executable} -m pytest", None, budget=budget)
    budget.take()  # the probe's own run is the one unit there is
    with pytest.raises(MP._Stop) as stop:
        run(repo, ["tests/test_x.py::test_x[1]"])
    assert stop.value.state == MP.CAP
    assert len(calls) == 1  # the fallback was never launched
    present = MP.command_present(f"{sys.executable} -m pytest", None, budget=budget)
    with pytest.raises(MP._Stop):
        present(repo, ["tests/test_x.py::test_x[1]"])
    assert len(calls) == 1


def test_a_flake_during_the_context_check_is_not_reproducible_not_a_context(repo):
    base, members = range_of(repo, 2)
    state = {"id_old_alone": 0}

    def run(tree: Path, ids: list[str]) -> bool | None:
        both = (tree / "m1.txt").is_file() and (tree / "m2.txt").is_file()
        if ids == ["id_old"] and both:  # only the context check asks for one id alone
            state["id_old_alone"] += 1
            return state["id_old_alone"] % 2 == 0  # one-off failure, then pass: flaky
        return not ("id_old" in ids and both)

    def present(tree: Path, ids: list[str]) -> bool:
        return ids != ["id_new"] or (tree / "m2.txt").is_file()

    got = MP.probe_members(repo, base, members, ["id_old", "id_new"], run, present=present)
    assert got.state == MP.NOT_REPRODUCIBLE
    assert (got.culprits, got.context, got.cleared) == ((), (), ())


def test_an_id_a_tree_does_not_have_is_not_a_failure_there(repo):
    base, members = range_of(repo, 2)  # item1 adds a failing id_b; item2 breaks id_a

    def run(tree: Path, ids: list[str]) -> bool | None:
        b = (tree / "m1.txt").is_file()
        broken = (tree / "m2.txt").is_file()
        return not (("id_b" in ids and b) or ("id_a" in ids and broken))

    def present(tree: Path, ids: list[str]) -> bool:
        return ids != ["id_b"] or (tree / "m1.txt").is_file()

    got = MP.probe_members(repo, base, members, ["id_a", "id_b"], run, present=present)
    assert got.state == MP.FOUND, got
    assert got.culprits == ("item1", "item2")  # each breaks an id of its own
    assert got.context == ()


def test_a_presence_that_cannot_be_told_is_undecided_not_a_culprit(repo):
    base, members = range_of(repo, 2)
    run = broken_when("m1.txt", "m2.txt")
    got = find(repo, base, members, run, present=lambda tree, ids: None)
    assert got.state == MP.UNDECIDED
    assert (got.culprits, got.cleared) == ((), ())


def test_a_selection_option_of_the_command_does_not_hide_a_case_from_collection(repo):
    body = (
        "import pytest\n\ndef test_keep():\n    pass\n\n"
        "@pytest.mark.parametrize('n', [0, 1])\ndef test_x(n):\n    pass\n"
    )
    (repo / "tests/test_x.py").write_text(body, encoding="utf-8")
    present = MP.command_present(f"{sys.executable} -m pytest -q -k keep -p no:cacheprovider", None)
    assert present(repo, ["tests/test_x.py::test_x[1]"]) is True
    assert present(repo, ["tests/test_x.py::test_x[7]"]) is False


def test_a_failure_that_needs_both_members_keeps_both_as_culprits(repo):
    base, members = range_of(repo, 2)

    def run(tree: Path, ids: list[str]) -> bool | None:
        both = (tree / "m1.txt").is_file() and (tree / "m2.txt").is_file()
        return not (both and len(ids) > 1)  # fails only when the two ids run together

    def present(tree: Path, ids: list[str]) -> bool:
        return ids != ["id_new"] or (tree / "m1.txt").is_file()

    got = MP.probe_members(repo, base, members, ["id_old", "id_new"], run, present=present)
    assert got.state == MP.FOUND, got
    assert got.culprits == ("item1", "item2")  # joint: named, never cleared, never "passed"
    assert got.context == ()


def test_a_pass_before_the_range_that_does_not_repeat_is_not_reproducible(repo):
    base, members = range_of(repo, 2)
    seen = {"n": 0}

    def run(tree: Path, ids: list[str]) -> bool | None:
        if ids == ["id_new"] and not (tree / "m1.txt").is_file():
            seen["n"] += 1
            return seen["n"] == 1  # passes once, then fails: unstable before the range
        if ids == ["id_old"] and not (tree / "m1.txt").is_file():
            return False  # the old failure
        return not ((tree / "m1.txt").is_file() and "id_new" in ids) and "id_old" not in ids

    got = MP.probe_members(repo, base, members, ["id_old", "id_new"], run)
    assert got.state == MP.NOT_REPRODUCIBLE
    assert (got.culprits, got.cleared) == ((), ())


def test_a_selection_option_of_the_command_cannot_deselect_the_victim(monkeypatch, repo):
    seen: list[str] = []

    def fake(gdef, tree, **kw):
        seen.append(gdef.command)
        return "passed", {}

    monkeypatch.setattr(MP.G, "run_command_gate", fake)
    run = MP.command_runner(f"{sys.executable} -m pytest -q -k other", None)
    assert run(repo, FAILING) is True
    assert seen and seen[0].endswith("-m '' -k ''")  # the later -k wins: nothing is deselected


def test_the_second_base_run_happens_in_the_same_tree(repo):
    base, members = range_of(repo, 2)
    trees: list[Path] = []

    def run(tree: Path, ids: list[str]) -> bool | None:
        if len(ids) == 1 and not (tree / "m1.txt").is_file():
            trees.append(tree)
        return "id_old" not in ids and not ((tree / "m1.txt").is_file() and "id_new" in ids)

    MP.probe_members(repo, base, members, ["id_old", "id_new"], run)
    assert len(trees) >= 4  # both ids, twice each
    assert trees[0] == trees[1] and trees[2] == trees[3]


def test_a_deselect_option_of_the_command_cannot_hide_a_victim(monkeypatch, repo):
    seen: list[str] = []

    def fake(gdef, tree, **kw):
        seen.append(gdef.command)
        return "passed", {}

    monkeypatch.setattr(MP.G, "run_command_gate", fake)
    run = MP.command_runner(
        f"{sys.executable} -m pytest -q --deselect tests/test_x.py::test_x --deselect=other", None
    )
    assert run(repo, FAILING) is True
    assert seen and "--deselect" not in seen[0]


def test_a_deselect_option_cannot_hide_a_case_from_collection(repo):
    body = "import pytest\n\n@pytest.mark.parametrize('n', [0, 1])\ndef test_x(n):\n    pass\n"
    (repo / "tests/test_x.py").write_text(body, encoding="utf-8")
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider --deselect tests/test_x.py::test_x[1]"
    present = MP.command_present(cmd, None)
    assert present(repo, ["tests/test_x.py::test_x[1]"]) is True


def test_a_parameter_the_tree_lacks_is_unknown_not_preexisting_when_a_sibling_fails(repo):
    body = "import pytest\n\n@pytest.mark.parametrize('n', ['old'])\ndef test_x(n):\n    assert False\n"
    (repo / "tests/test_x.py").write_text(body, encoding="utf-8")
    run = MP.command_runner(f"{sys.executable} -m pytest -q -p no:cacheprovider", None)
    assert run(repo, ["tests/test_x.py::test_x[new]"]) is None  # the sibling's failure is not its


def _listing(monkeypatch, out: str, outcome: str = "passed") -> list[str]:
    calls: list[str] = []

    def fake(gdef, tree, **kw):
        calls.append(gdef.command)
        kw["keep_output"](out)
        return outcome, {}

    monkeypatch.setattr(MP.G, "run_command_gate", fake)
    return calls


def test_a_declared_runner_proves_a_new_test_absent_from_its_listing(monkeypatch, repo):
    # go: the base predates TestNew, so `go test -list` names nothing: absent, as for pytest
    calls = _listing(monkeypatch, "ok  \tpkg\t0.01s\n")
    present = MP.command_present("go test ./...", None)
    assert present(repo, ["TestNew"]) is False
    assert "-list" in calls[0]


def test_a_declared_runner_finds_a_listed_test_and_its_subtests(monkeypatch, repo):
    _listing(monkeypatch, "TestOld\nok  \tpkg\t0.01s\n")
    present = MP.command_present("go test ./...", None)
    assert present(repo, ["TestOld"]) is True
    assert present(repo, ["TestNew"]) is False  # a non-empty listing that lacks it
    # a listing stops at the parent: a subtest of a listed test is neither proven nor refuted
    assert present(repo, ["TestOld/sub"]) is None


def test_a_declared_runner_without_a_collect_command_leaves_it_to_the_run(monkeypatch, repo):
    calls = _listing(monkeypatch, "")
    present = MP.command_present("cargo test", None)
    assert present(repo, ["tests::new"]) is True  # nothing can prove absence: the run decides
    assert calls == []


def test_a_declared_listing_that_did_not_finish_proves_nothing(monkeypatch, repo):
    _listing(monkeypatch, "", outcome="failed")
    present = MP.command_present("go test ./...", None)
    assert present(repo, ["TestNew"]) is None


def test_a_definitely_absent_id_decides_over_an_undecidable_subtest(monkeypatch, repo):
    _listing(monkeypatch, "TestOld\nok  \tpkg\t0.01s\n")
    present = MP.command_present("go test ./...", None)
    assert present(repo, ["TestOld/sub", "TestNew"]) is False
