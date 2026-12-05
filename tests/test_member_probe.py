"""Which merged change broke a failing test (CL-member-probe): only the failing ids, on subsets
of the merged range, bounded, and nothing is cleared on a guess."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from ddflow.services.ci import member_probe as MP

PYTEST = MP.TRN.PYTEST

FAILING = ["tests/test_x.py::test_x"]


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def merge(repo: Path, name: str, files: dict[str, str]) -> str:
    git(repo, "checkout", "-q", "-b", name)
    commit(repo, files, name)
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", f"merge {name}", name)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "t")
    git(root, "config", "user.email", "t@example.invalid")
    commit(root, {"tests/test_x.py": "def test_x():\n    pass\n"}, "base")
    return root


def range_of(repo: Path, n: int = 6) -> tuple[str, list[MP.Member]]:
    base = git(repo, "rev-parse", "HEAD")
    members = [
        MP.Member(f"item{i}", merge(repo, f"item{i}", {f"m{i}.txt": "x\n"}))
        for i in range(1, n + 1)
    ]
    return base, members


def broken_when(*names: str, seen: list | None = None):
    """A runner that fails the failing test exactly when the tree holds every one of ``names``."""

    def run(tree: Path, ids: list[str]) -> bool | None:
        if seen is not None:
            seen.append(list(ids))
        return not all((tree / n).is_file() for n in names)

    return run


def find(repo, base, members, run, **kw) -> MP.Culprit:
    return MP.probe_members(repo, base, members, FAILING, run, **kw)


def test_the_one_member_that_broke_it_is_found_and_the_rest_cleared(repo):
    base, members = range_of(repo)
    seen: list = []
    got = find(repo, base, members, broken_when("m4.txt", seen=seen))
    assert got.state == MP.FOUND
    assert got.culprits == ("item4",)
    assert got.cleared == ("item1", "item2", "item3", "item5", "item6")
    assert got.suspects == ()
    assert all(ids == FAILING for ids in seen)  # only the failing ids, never the suite


def test_an_interacting_pair_is_reported_as_a_pair(repo):
    base, members = range_of(repo)
    got = find(repo, base, members, broken_when("m2.txt", "m5.txt"))
    assert got.state == MP.FOUND
    assert got.culprits == ("item2", "item5")


def test_two_independent_breakages_are_both_found(repo):
    base, members = range_of(repo)

    def run(tree: Path, ids: list[str]) -> bool | None:
        return not ((tree / "m2.txt").is_file() or (tree / "m5.txt").is_file())

    got = find(repo, base, members, run)
    assert got.state == MP.FOUND
    assert got.culprits == ("item2", "item5")
    assert "item2" not in got.cleared and "item5" not in got.cleared


def test_a_subset_that_cannot_be_built_clears_nobody(repo):
    base = git(repo, "rev-parse", "HEAD")
    one = MP.Member("item1", merge(repo, "item1", {"shared.txt": "one\n"}))
    two = MP.Member("item2", merge(repo, "item2", {"shared.txt": "two\n"}))  # needs item1
    got = find(repo, base, [one, two], broken_when("shared.txt", "never"))
    assert got.state == MP.NOT_REPRODUCIBLE

    def run(tree: Path, ids: list[str]) -> bool | None:
        f = tree / "shared.txt"
        return not (f.is_file() and f.read_text() == "two\n")

    got = find(repo, base, [one, two], run)
    assert got.state == MP.UNDECIDED
    assert got.cleared == ()
    assert got.suspects == ("item1", "item2")


def test_a_run_that_could_not_be_made_is_unknown_never_bad(repo):
    base, members = range_of(repo, 3)
    got = find(repo, base, members, lambda tree, ids: None)
    assert got.state == MP.UNAVAILABLE
    assert (got.culprits, got.cleared) == ((), ())
    assert got.suspects == ("item1", "item2", "item3")


def test_a_flaky_failure_names_every_member_and_clears_none(repo):
    base, members = range_of(repo, 3)
    answers = iter([False, True])
    got = find(repo, base, members, lambda tree, ids: next(answers, True))
    assert got.state == MP.NOT_REPRODUCIBLE
    assert got.cleared == ()
    assert got.suspects == ("item1", "item2", "item3")


def test_a_test_failing_before_the_range_blames_no_member(repo):
    base, members = range_of(repo, 3)
    got = find(repo, base, members, lambda tree, ids: False)
    assert got.state == MP.PREEXISTING
    assert (got.culprits, got.cleared) == ((), ())


def test_the_probe_cap_is_kept(repo):
    base, members = range_of(repo)
    seen: list = []
    got = find(repo, base, members, broken_when("m4.txt", seen=seen), max_probes=3)
    assert got.state == MP.CAP
    assert len(seen) <= 3
    assert got.cleared == ()
    assert "item4" in got.suspects


def test_commit_members_reads_the_first_parent_range(repo):
    base, members = range_of(repo, 2)
    commit(repo, {".ddflow/events/a.jsonl": "{}\n"}, "events: only the log")
    head = git(repo, "rev-parse", "HEAD")
    names = {members[0].sha: "T1"}
    got = MP.commit_members(repo, base, head, names)
    assert [(m.name, m.sha) for m in got] == [
        ("T1", members[0].sha),
        (members[1].sha[:12], members[1].sha),
    ]


@pytest.mark.parametrize(
    ("body", "expected"),
    [("def test_x():\n    pass\n", True), ("def test_x():\n    assert False\n", False),
     ("import nothing_like_this\n", False)],
)  # fmt: skip
def test_the_default_runner_reads_pytest_honestly(repo, body, expected):
    (repo / "tests/test_x.py").write_text(body, encoding="utf-8")
    run = MP.command_runner(f"{sys.executable} -m pytest -q -p no:cacheprovider", None)
    assert run(repo, FAILING) is expected


def test_the_default_runner_passes_a_test_the_tree_does_not_have_yet(repo):
    run = MP.command_runner(f"{sys.executable} -m pytest -q -p no:cacheprovider", None)
    assert run(repo, ["tests/test_later.py::test_new"]) is True


def test_a_test_not_yet_in_its_file_does_not_read_as_failing(repo):
    run = MP.command_runner(f"{sys.executable} -m pytest -q -p no:cacheprovider", None)
    assert run(repo, ["tests/test_x.py::test_added_later"]) is True


def test_a_command_that_is_not_pytest_cannot_probe(repo):
    run = MP.command_runner("make test", None)
    assert run(repo, FAILING) is None


def test_ddflow_bisect_members_names_the_commit_that_broke_the_test(repo):
    from ddflow.api import bisect as API

    base = git(repo, "rev-parse", "HEAD")
    merge(repo, "good", {"a.txt": "x\n"})
    bad = merge(repo, "bad", {"tests/test_x.py": "def test_x():\n    assert False\n"})
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider {{tests}}"
    out = API.bisect(repo, FAILING[0], cmd, members=f"{base}..main")
    assert out.exit == 0, out.reason
    assert out.data["state"] == "found"
    assert out.data["polluters"] == [bad[:12]]
    assert len(out.data["cleared"]) == 1


def test_ddflow_bisect_members_needs_a_range(repo):
    from ddflow.api import bisect as API

    out = API.bisect(repo, FAILING[0], "pytest {tests}", members="main")
    assert out.exit == 1
    assert "BASE..HEAD" in out.reason


def test_a_base_pass_that_does_not_repeat_blames_nobody(repo):
    base, members = range_of(repo, 3)
    calls: list = []

    def run(tree: Path, ids: list[str]) -> bool | None:
        held = sum((tree / f"m{i}.txt").is_file() for i in (1, 2, 3))
        calls.append(held)
        if held == 0:
            return calls.count(0) == 1  # passes once, then fails: flaky before the range
        return False

    got = find(repo, base, members, run)
    assert got.state == MP.NOT_REPRODUCIBLE
    assert (got.culprits, got.cleared) == ((), ())


def test_the_clearing_pass_is_run_twice(repo):
    base, members = range_of(repo, 3)
    rest: list = []

    def run(tree: Path, ids: list[str]) -> bool | None:
        has = [(tree / f"m{i}.txt").is_file() for i in (1, 2, 3)]
        if has == [True, False, True]:  # everything but the culprit
            rest.append(1)
            return len(rest) == 1
        return not has[1]

    got = find(repo, base, members, run)
    assert got.state == MP.NOT_REPRODUCIBLE
    assert got.cleared == ()


def test_a_test_moved_by_a_later_change_does_not_clear_the_one_that_broke_it(repo):
    base = git(repo, "rev-parse", "HEAD")
    broke = MP.Member("broke", merge(repo, "broke", {"bug.txt": "x\n"}))
    moved = MP.Member(
        "moved", merge(repo, "moved", {"tests/test_y.py": "def test_y():\n    pass\n"})
    )

    def run(tree: Path, ids: list[str]) -> bool | None:
        return not ((tree / "bug.txt").is_file() and (tree / "tests/test_y.py").is_file())

    got = find(repo, base, [broke, moved], run)
    assert got.state == MP.FOUND
    assert got.culprits == ("broke", "moved")


@pytest.mark.parametrize(
    ("ev", "wanted", "expected"),
    [
        # a file asked by the caller: any failing node in it is the failure asked about
        ({"exit": 1, "failed_tests": ["tests/test_b.py::test_b"]},
         ["tests/test_a.py::test_a", "tests/test_b.py"], False),
        # another test failing, none that was asked: unknown, never a pass
        ({"exit": 1, "failed_tests": ["tests/test_b.py::test_other"]},
         ["tests/test_b.py::test_new"], None),
        # a parametrised id asked without its parameter
        ({"exit": 1, "failed_tests": ["tests/test_b.py::test_y[1]"]},
         ["tests/test_a.py::test_new", "tests/test_b.py::test_y"], False),
        # the file did not load
        ({"exit": 2, "failed_tests": ["tests/test_b.py"]},
         ["tests/test_b.py::test_y"], False),
        # a class asked by its id: a failing method beneath it is the failure asked about
        ({"exit": 1, "failed_tests": ["tests/test_a.py::TestA::test_a"]},
         ["tests/test_a.py::TestA", "tests/test_b.py::test_new"], False),
        # a test pytest's own configuration added failed, none that was asked: unknown
        ({"exit": 1, "failed_tests": ["tests/test_other.py::test_z"]},
         ["tests/test_b.py::test_y"], None),
        # exit 1 and nothing named: pytest's configuration may have added tests, so unknown
        ({"exit": 1, "failed_tests": []}, ["tests/test_b.py::test_y"], None),
        # nothing about what was asked: unknown
        ({"exit": 3, "failed_tests": []}, ["tests/test_b.py::test_y"], None),
    ],
)  # fmt: skip
def test_the_verdict_matches_failures_to_the_ask(ev, wanted, expected):
    assert MP._verdict(PYTEST, "failed", ev, wanted) is expected


def test_bisect_members_needs_the_placeholder_too(repo):
    from ddflow.api import bisect as API

    out = API.bisect(repo, FAILING[0], "pytest -q", members="HEAD..HEAD")
    assert out.exit == 1
    assert "{tests}" in out.reason


def test_a_placeholder_glued_to_a_word_is_not_a_placeholder(repo):
    from ddflow.api import bisect as API

    out = API.bisect(repo, FAILING[0], "pytest -q{tests}", members="HEAD..HEAD")
    assert out.exit == 1
    assert "{tests}" in out.reason


def test_only_the_placeholder_is_taken_out_of_the_command(monkeypatch, repo):
    from ddflow.api import bisect as API

    seen: list[str] = []
    monkeypatch.setattr(
        API.MP,
        "command_runner",
        lambda command, cfg, **kw: seen.append(command) or (lambda t, i: True),
    )
    API.bisect(
        repo, FAILING[0], 'pytest -q --deselect "t.py::t[a  b]" {tests}', members="HEAD..HEAD"
    )
    assert seen == ['pytest -q --deselect "t.py::t[a  b]" ']


def test_an_unrelated_failure_beside_a_widened_ask_is_never_a_pass():
    wanted = ["tests/a.py::test_new", "tests/b.py::test_b"]
    for ev in (
        {"exit": 1, "failed_tests": ["tests/a.py::other"]},
        {"exit": 1, "failed_tests": []},  # a summary that could not be parsed
        {"exit": 1, "failed_tests": ["tests/a.py::other"], "failed_tests_more": 3},
    ):
        assert MP._verdict(PYTEST, "failed", ev, wanted) is None
    assert MP._verdict(PYTEST, "passed", {}, wanted) is True


def test_a_fractional_timeout_is_kept_not_dropped(monkeypatch, repo):
    seen: list[int] = []

    def fake(gdef, tree, **kw):
        seen.append(gdef.timeout_s)
        return "passed", {}

    monkeypatch.setattr(MP.G, "run_command_gate", fake)
    run = MP.command_runner(f"{sys.executable} -m pytest -q", None, timeout_s=0.5)
    assert run(repo, FAILING) is True
    assert seen == [1]


@pytest.mark.parametrize("cmd", ["pytest -q {tests}", 'pytest -q "{tests}"', "pytest -q '{tests}'"])
def test_a_quoted_placeholder_is_a_placeholder(cmd, monkeypatch, repo):
    from ddflow.api import bisect as API

    seen: list[str] = []
    monkeypatch.setattr(
        API.MP,
        "command_runner",
        lambda command, cfg, **kw: seen.append(command) or (lambda t, i: True),
    )
    API.bisect(repo, FAILING[0], cmd, members="HEAD..HEAD")
    assert seen == ["pytest -q "]


def test_a_comma_inside_a_parameter_is_part_of_the_id():
    assert MP.split_ids("a.py::t[x,y], b.py::u") == ["a.py::t[x,y]", "b.py::u"]
    assert MP.split_ids("a.py::t[1],a.py::t[2]") == ["a.py::t[1]", "a.py::t[2]"]


def test_a_range_git_cannot_list_is_unavailable_not_empty(repo):
    from ddflow.api import bisect as API

    out = API.bisect(repo, FAILING[0], "pytest {tests}", members="HEAD..HEAD")
    assert out.exit == 2 and out.data["state"] == MP.UNAVAILABLE  # an empty range
    base = git(repo, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match=r"could not tell|could not list"):
        MP.commit_members(repo, base, "0" * 40, {})


def test_the_json_form_keeps_cleared_and_suspects_and_a_git_failure_renders(repo, monkeypatch):
    from ddflow.api import bisect as API
    from ddflow.surfaces.declared import export as EX

    base = git(repo, "rev-parse", "HEAD")
    merge(repo, "one", {"a.txt": "x\n"})
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider {{tests}}"
    out = API.bisect(repo, FAILING[0], cmd, members=f"{base}..main")
    for key in ("mode", "cleared", "suspects", "probes"):
        assert key in out.data
    assert "unknown" not in EX._bisect_text(out, {})

    def broken(*a, **k):
        raise ValueError("git could not list")

    monkeypatch.setattr(API.MP, "commit_members", broken)
    out = API.bisect(repo, FAILING[0], cmd, members=f"{base}..main")
    assert out.exit == 2
    assert "unknown" in EX._bisect_text(out, {})
    assert "git could not list" in EX._bisect_text(out, {})


def test_a_lucky_pass_in_the_search_never_names_an_innocent_change(repo):
    base, members = range_of(repo, 4)
    lone = {"n": 0}

    def run(tree: Path, ids: list[str]) -> bool | None:
        has = [(tree / f"m{i}.txt").is_file() for i in (1, 2, 3, 4)]
        if has == [False, False, False, True]:  # item4 alone: passes once, by luck
            lone["n"] += 1
            return lone["n"] == 1
        return not has[3]

    got = find(repo, base, members, run)
    assert "item3" not in got.culprits
    assert got.state == MP.NOT_REPRODUCIBLE
    assert got.cleared == ()


def test_a_config_only_commit_is_a_member_but_a_log_only_commit_is_not(repo):
    base = git(repo, "rev-parse", "HEAD")
    cfg = merge(repo, "cfg", {".ddflow/config.toml": "[ci]\n"})
    merge(repo, "records", {".ddflow/events/a.jsonl": "{}\n", ".ddflow/blobs/00/x.json": "{}\n"})
    got = MP.commit_members(repo, base, "main", {})
    assert [m.sha for m in got] == [cfg]


def test_a_wrapper_is_never_swapped_for_plain_pytest(repo):
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    for wrapper in ("make test", "tox -e py311 --"):
        assert MP.command_runner(wrapper, None)(repo, FAILING) is None


def test_a_range_over_diverged_history_is_refused(repo):
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "-b", "side")
    side = commit(repo, {"side.txt": "x\n"}, "side")
    git(repo, "checkout", "-q", "main")
    commit(repo, {"main.txt": "x\n"}, "main")
    with pytest.raises(ValueError, match="not an ancestor"):
        MP.commit_members(repo, git(repo, "rev-parse", "main"), side, {})
    assert base


def test_an_absolute_victim_path_is_read_in_the_subset_not_the_primary(repo):
    from ddflow.api import bisect as API

    base = git(repo, "rev-parse", "HEAD")
    bad = merge(repo, "bad", {"tests/test_x.py": "def test_x():\n    assert False\n"})
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider {{tests}}"
    out = API.bisect(repo, f"{repo}/tests/test_x.py::test_x", cmd, members=f"{base}..main")
    assert out.data["state"] == "found"
    assert out.data["polluters"] == [bad[:12]]
    out = API.bisect(repo, "/etc/hosts::t", cmd, members=f"{base}..main")
    assert out.exit == 1


def test_a_base_beside_the_first_parent_line_is_refused(repo):
    git(repo, "checkout", "-q", "-b", "side")
    side = commit(repo, {"side.txt": "x\n"}, "side")
    git(repo, "checkout", "-q", "main")
    commit(repo, {"m1.txt": "x\n"}, "m1")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    with pytest.raises(ValueError, match="first-parent"):
        MP.commit_members(repo, side, "main", {})


def test_a_rename_into_the_records_is_still_a_change(repo):
    commit(repo, {".ddflow/config.toml": "[ci]\nx = 1\n"}, "config")
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "config", "diff.renames", "true")
    git(repo, "checkout", "-q", "-b", "mv")
    (repo / ".ddflow/events").mkdir(parents=True)
    git(repo, "mv", ".ddflow/config.toml", ".ddflow/events/config.toml")
    git(repo, "commit", "-q", "-m", "mv")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge mv", "mv")
    assert len(MP.commit_members(repo, base, "main", {})) == 1


@pytest.mark.parametrize(
    "cmd",
    ["make test", "tox -e py311 --", "uv run tox"],
)
def test_a_command_without_pytest_is_not_pytest(cmd):
    assert PYTEST.recognizes(cmd) is False


@pytest.mark.parametrize(
    "cmd",
    ["pytest -q", "uv run --with pytest-xdist pytest -q", "python -m pytest", "FOO=1 pytest -q"],
)
def test_pytest_and_runners_are_pytest(cmd):
    assert PYTEST.recognizes(cmd) is True


def test_a_dotted_directory_is_inside_the_repository(repo):
    from ddflow.api import bisect as API

    assert API._relative(repo, f"{repo}/..fixtures/test_x.py::t") == "..fixtures/test_x.py::t"
    assert API._relative(repo, "../x.py::t") == ""


def test_a_parameter_added_inside_the_range_is_found(repo):
    from ddflow.api import bisect as API

    one = "import pytest\n\n@pytest.mark.parametrize('n', [1])\ndef test_p(n):\n    assert n\n"
    commit(repo, {"tests/test_p.py": one}, "one case")
    base = git(repo, "rev-parse", "HEAD")
    merge(repo, "harmless", {"a.txt": "x\n"})
    two = one.replace("[1]", "[1, 0]")
    bad = merge(repo, "bad", {"tests/test_p.py": two})
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider {{tests}}"
    out = API.bisect(repo, "tests/test_p.py::test_p[0]", cmd, members=f"{base}..main")
    assert out.data["state"] == "found", out.data
    assert out.data["polluters"] == [bad[:12]]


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
