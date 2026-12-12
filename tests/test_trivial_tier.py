"""Bbd88c54354: a trivial change (format-only, docs-only, comment/typo) runs the trivial tier.

A ruff-format-only, docs-only or comment-only change changes no behavior, so it pays the full
cross-family review (rubber_duck + critic) and the whole-suite ci. This pins the trivial tier:
`diff_is_trivial` accepts such a change (so it skips review + full-ci and still owes a scoped
test run and a no-behavior-change declaration), and rejects a logic change.
"""

from __future__ import annotations

import subprocess

import pytest
from conftest import run_cli

from ddflow.config import Config
from ddflow.core.model import Item, fold
from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog
from ddflow.services import completion as CO
from ddflow.services import gates as G
from ddflow.services import testscope as TSC
from ddflow.services.docsonly import TRIVIAL_EXCUSED_GATES, diff_is_docs_only, diff_is_trivial
from ddflow.services.testscope import unit_tests_scope
from ddflow.services.testselect import Selected, Selection


@pytest.fixture(autouse=True)
def _opted_in(monkeypatch):
    """The inert tier is opt-in; these tests are about the tier."""
    monkeypatch.setenv("DDFLOW_GATES_INERT_CHANGE_TIER", "on")


def _state(repo):
    return fold(EventLog(repo).read_all())


def _commit(repo, path: str, content: str) -> None:
    f = repo / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(content)
    subprocess.run(["git", "-C", str(repo), "add", path], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)


def _worktree_change(repo, path: str, base_content: str, changed_content: str):
    """A claimed worktree whose tracked ``path`` is edited and committed."""
    run_cli(repo, "init")
    _commit(repo, path, base_content)
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/**")
    code, out, err = run_cli(repo, "claim", "T1", agent="a1")
    assert code == 0, out + err
    it = _state(repo).items["T1"]
    tree = W.load_path(repo, it.worktree)
    (tree / path).write_text(changed_content)
    subprocess.run(["git", "-C", str(tree), "add", path], check=True)
    subprocess.run(["git", "-C", str(tree), "commit", "-qm", "change"], check=True)
    return it


def _pipeline(repo, cfg):
    it = _state(repo).items["T1"]
    return G.status(
        _state(repo), cfg, "T1", None, diff=lambda: CO.changed_paths(repo, it), repo=repo
    )


def _with_ci(cfg) -> Config:
    cfg.gates.task_pipeline = [*cfg.gates.task_pipeline, "ci"]
    return cfg


def test_a_format_only_change_accepts_the_trivial_tier(repo):
    cfg = _with_ci(Config.load(repo))
    it = _worktree_change(repo, "src/mod.py", "x=1\n", "x = 1\n")
    assert diff_is_trivial(it, cfg, repo, CO.changed_paths(repo, it))
    s = _pipeline(repo, cfg)
    for excused in TRIVIAL_EXCUSED_GATES:
        assert excused not in s.pipeline, s.pipeline
    assert "unit_tests" in s.pipeline  # the scoped test run is still owed
    assert not CO.needs_independent_reviewer(it, cfg, CO.changed_paths(repo, it), repo)


def test_a_comment_only_change_accepts_the_trivial_tier(repo):
    cfg = _with_ci(Config.load(repo))
    it = _worktree_change(repo, "src/mod.py", "x = 1\n# old note\n", "x = 1\n# new note\n")
    assert diff_is_trivial(it, cfg, repo, CO.changed_paths(repo, it))
    s = _pipeline(repo, cfg)
    assert "rubber_duck" not in s.pipeline and "critic" not in s.pipeline and "ci" not in s.pipeline


def test_a_logic_change_does_not_accept_the_trivial_tier(repo):
    cfg = _with_ci(Config.load(repo))
    it = _worktree_change(repo, "src/mod.py", "x = 1\n", "x = 2\n")
    assert not diff_is_trivial(it, cfg, repo, CO.changed_paths(repo, it))
    s = _pipeline(repo, cfg)
    assert "rubber_duck" in s.pipeline and "critic" in s.pipeline and "ci" in s.pipeline, s.pipeline
    assert CO.needs_independent_reviewer(it, cfg, CO.changed_paths(repo, it), repo)


def test_an_event_log_only_change_skips_the_review_and_ci_gates(repo):
    """DX-docs-comment-only-skip-by-default: ddflow's log layer is no code, so an event-log-only
    change plans no review, no whole-suite ci and no test run (it kept all three before)."""
    cfg = _with_ci(Config.load(repo))
    cfg.gates.unit_tests_scope = "selected"
    it = _worktree_change(repo, ".ddflow/events/fixture.jsonl", "", "\n")
    tree = W.load_path(repo, it.worktree)

    status = _pipeline(repo, cfg)
    scope = unit_tests_scope(cfg, _state(repo), it, "uv run pytest -q", tree)

    assert not set(TRIVIAL_EXCUSED_GATES) & set(status.pipeline)
    assert "unit_tests" not in status.pipeline
    assert (scope.scope, scope.needs_ci) == ("covered", False)


def test_a_logic_change_already_landed_is_not_trivial_from_the_primary(repo):
    """After `merge` the item's change is on main and the primary's HEAD IS the base: a
    base-vs-HEAD AST compare is empty and read "format-only", so a landed logic change was
    excused from review and ci. Nothing to compare means not trivial."""
    cfg = _with_ci(Config.load(repo))
    it = _worktree_change(repo, "src/mod.py", "x = 1\n", "x = 2\n")
    subprocess.run(["git", "-C", str(repo), "merge", "-q", "--ff-only", it.branch], check=True)
    assert not diff_is_trivial(it, cfg, repo, ["src/mod.py"])


def test_a_starred_unpacking_change_is_not_trivial(repo):
    """rubber_duck: `*a, = range(3)` is code (starred unpacking), not a comment, so it must
    never read as trivial."""
    cfg = _with_ci(Config.load(repo))
    it = _worktree_change(repo, "src/mod.py", "a = range(3)\n", "*a, = range(3)\n")
    assert not diff_is_trivial(it, cfg, repo, CO.changed_paths(repo, it))


def test_a_shebang_change_is_not_trivial(repo):
    """rubber_duck/grok: a shebang (`#!...`) is a comment the AST ignores but which changes
    which interpreter runs the file, so it must never read as trivial."""
    cfg = _with_ci(Config.load(repo))
    it = _worktree_change(
        repo, "src/mod.py", "#!/usr/bin/env python3\nx = 1\n", "#!/usr/bin/env python2\nx = 1\n"
    )
    assert not diff_is_trivial(it, cfg, repo, CO.changed_paths(repo, it))


def test_a_mode_only_change_is_not_trivial(repo):
    """critic: a `chmod +x` (mode 100644 -> 100755) changes executability, not the bytes, so
    it must never read as trivial."""
    cfg = _with_ci(Config.load(repo))
    run_cli(repo, "init")
    _commit(repo, "src/mod.py", "x = 1\n")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/**")
    code, out, err = run_cli(repo, "claim", "T1", agent="a1")
    assert code == 0, out + err
    it = _state(repo).items["T1"]
    tree = W.load_path(repo, it.worktree)
    subprocess.run(["git", "-C", str(tree), "add", "--chmod=+x", "src/mod.py"], check=True)
    subprocess.run(["git", "-C", str(tree), "commit", "-qm", "chmod +x"], check=True)
    assert not diff_is_trivial(it, cfg, repo, CO.changed_paths(repo, it))


def test_a_mode_change_on_a_glob_named_file_is_not_trivial(repo):
    """critic: `git ls-tree` path args are glob PATTERNS, so a tracked file literally named
    ``a*.py`` would match every ``src/a*.py`` entry and read back the first match's mode. A
    `chmod +x` on the ``*``-named file must then still read as a mode change (not trivial),
    so ``_mode`` matches the path literally."""
    cfg = _with_ci(Config.load(repo))
    run_cli(repo, "init")
    _commit(repo, "src/a!.py", "y = 1\n")
    _commit(repo, "src/a*.py", "x = 1\n")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/**")
    code, out, err = run_cli(repo, "claim", "T1", agent="a1")
    assert code == 0, out + err
    it = _state(repo).items["T1"]
    tree = W.load_path(repo, it.worktree)
    subprocess.run(["git", "-C", str(tree), "add", "--chmod=+x", ":(literal)src/a*.py"], check=True)
    subprocess.run(
        ["git", "-C", str(tree), "commit", "-qm", "chmod +x the *-named file"], check=True
    )
    assert not diff_is_trivial(it, cfg, repo, CO.changed_paths(repo, it))


def test_a_dirty_logic_edit_on_a_glob_named_file_is_not_trivial(repo):
    """rubber_duck: `git diff` path args are glob patterns too, so a tracked ``[a].py`` (a
    char class) would not match its own name, the dirty fail-close would read an empty diff and
    skip judging the uncommitted edit. An uncommitted logic edit on the ``[``-named file must
    still fail closed, so ``_is_format_or_comment`` matches each path literally like ``_mode``."""
    cfg = _with_ci(Config.load(repo))
    run_cli(repo, "init")
    f = repo / "src/[a].py"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("x=1\n")
    subprocess.run(["git", "-C", str(repo), "add", ":(literal)src/[a].py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/**")
    code, out, err = run_cli(repo, "claim", "T1", agent="a1")
    assert code == 0, out + err
    it = _state(repo).items["T1"]
    tree = W.load_path(repo, it.worktree)
    (tree / "src/[a].py").write_text("x = 1\n")  # committed: format-only, trivial on its own
    subprocess.run(["git", "-C", str(tree), "add", ":(literal)src/[a].py"], check=True)
    subprocess.run(["git", "-C", str(tree), "commit", "-qm", "format"], check=True)
    (tree / "src/[a].py").write_text("x = 2\n")  # UNCOMMITTED logic edit the fail-close must see
    assert not diff_is_trivial(it, cfg, repo, CO.changed_paths(repo, it))


def test_an_untracked_file_beside_a_docs_only_change_is_not_trivial(repo):
    """rubber_duck: ``_is_trivial`` classifies from COMMITTED changed paths, so a docs-only
    tracked change beside an UNTRACKED new code file would read trivial and skip the whole
    suite over real, unseen code. Untracked files fail closed."""
    from ddflow.services.testscope import _is_trivial

    cfg = _with_ci(Config.load(repo))
    run_cli(repo, "init")
    _commit(repo, "docs/a.md", "old\n")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "docs/**")
    code, out, err = run_cli(repo, "claim", "T1", agent="a1")
    assert code == 0, out + err
    it = _state(repo).items["T1"]
    tree = W.load_path(repo, it.worktree)
    (tree / "docs/a.md").write_text("new\n")
    subprocess.run(["git", "-C", str(tree), "add", "docs/a.md"], check=True)
    subprocess.run(["git", "-C", str(tree), "commit", "-qm", "docs edit"], check=True)
    f = tree / "src/new_feature.py"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("x = 1\n")  # UNTRACKED logic beside the docs-only change
    assert not _is_trivial(cfg, it, tree)


def test_a_dirty_tracked_file_outside_the_committed_change_is_not_trivial(repo):
    """rubber_duck: `diff_is_trivial` classifies from the committed change's paths, so a
    docs-only committed edit beside a DIRTY tracked file outside those paths (an uncommitted
    logic edit) would read trivial. The whole-tree dirty check fails closed."""
    cfg = _with_ci(Config.load(repo))
    run_cli(repo, "init")
    _commit(repo, "docs/a.md", "old\n")
    _commit(repo, "src/foo.py", "x = 1\n")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "docs/**")
    code, out, err = run_cli(repo, "claim", "T1", agent="a1")
    assert code == 0, out + err
    it = _state(repo).items["T1"]
    tree = W.load_path(repo, it.worktree)
    (tree / "docs/a.md").write_text("new\n")
    subprocess.run(["git", "-C", str(tree), "add", "docs/a.md"], check=True)
    subprocess.run(["git", "-C", str(tree), "commit", "-qm", "docs edit"], check=True)
    (tree / "src/foo.py").write_text("x = 2\n")  # DIRTY tracked, outside the docs change
    assert not diff_is_trivial(it, cfg, repo, CO.changed_paths(repo, it))


def test_a_staged_logic_edit_is_not_trivial(repo):
    """rubber_duck: `git diff HEAD` compares WORKTREE to HEAD and misses an index-only staged
    edit; the dirty scan must also compare the INDEX to HEAD, or a staged logic change beside a
    docs-only commit reads trivial."""
    cfg = _with_ci(Config.load(repo))
    run_cli(repo, "init")
    _commit(repo, "docs/a.md", "old\n")
    _commit(repo, "src/foo.py", "x = 1\n")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "docs/**")
    code, out, err = run_cli(repo, "claim", "T1", agent="a1")
    assert code == 0, out + err
    it = _state(repo).items["T1"]
    tree = W.load_path(repo, it.worktree)
    (tree / "docs/a.md").write_text("new\n")
    subprocess.run(["git", "-C", str(tree), "add", "docs/a.md"], check=True)
    subprocess.run(["git", "-C", str(tree), "commit", "-qm", "docs edit"], check=True)
    (tree / "src/foo.py").write_text("x = 2\n")  # logic edit
    subprocess.run(["git", "-C", str(tree), "add", "src/foo.py"], check=True)  # stage it
    subprocess.run(
        ["git", "-C", str(tree), "restore", "--source=HEAD", "--worktree", "src/foo.py"],
        check=True,
    )  # worktree back to HEAD; the INDEX still holds x = 2
    assert not diff_is_trivial(it, cfg, repo, CO.changed_paths(repo, it))


def test_docs_only_is_trivial_too(cfg):

    it = Item(id="X", kind="task", title="t", globs=["src/**"])
    assert diff_is_docs_only(it, cfg, ["docs/a.md", "README.md"])
    assert diff_is_trivial(it, cfg, None, ["docs/a.md", "README.md"])


def test_the_trivial_declaration_is_recorded_on_the_verdict(repo):
    """The no-behavior-change declaration shows on the verdict for a trivial change."""
    cfg = _with_ci(Config.load(repo))
    _worktree_change(repo, "src/mod.py", "x=1\n", "x = 1\n")
    v = CO.verdict(_state(repo), cfg, "T1", repo=repo)
    assert v.trivial, "a trivial change records its no-behavior-change declaration"


def test_no_readable_or_empty_diff_is_never_trivial(cfg):
    it = Item(id="X", kind="task", title="t", globs=["src/**"])
    assert not diff_is_trivial(it, cfg, None, None)
    assert not diff_is_trivial(it, cfg, None, [])


def test_a_staged_logic_edit_on_a_committed_path_is_not_trivial(repo):
    """critic: a staged logic edit to a file the committed comment-only change ALSO touches
    (its path is in ``paths``) is uncommitted work and must not ride the trivial tier; the
    earlier scan exempted paths already in ``paths``, so the logic edit was missed."""
    cfg = _with_ci(Config.load(repo))
    run_cli(repo, "init")
    _commit(repo, "src/foo.py", "x = 1\n")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/**")
    code, out, err = run_cli(repo, "claim", "T1", agent="a1")
    assert code == 0, out + err
    it = _state(repo).items["T1"]
    tree = W.load_path(repo, it.worktree)
    (tree / "src/foo.py").write_text("x=1\n")  # committed: format-only of "x = 1\n", trivial
    subprocess.run(["git", "-C", str(tree), "add", "src/foo.py"], check=True)
    subprocess.run(["git", "-C", str(tree), "commit", "-qm", "format"], check=True)
    (tree / "src/foo.py").write_text("x = 2\n")  # STAGED logic edit to the SAME committed path
    subprocess.run(["git", "-C", str(tree), "add", "src/foo.py"], check=True)
    subprocess.run(
        ["git", "-C", str(tree), "restore", "--source=HEAD", "--worktree", "src/foo.py"],
        check=True,
    )
    assert not diff_is_trivial(it, cfg, repo, CO.changed_paths(repo, it))


def _reader_scope(command, readers, monkeypatch, tmp_path):
    """The unit_tests scope for a trivial change with the given selected reader tests."""
    monkeypatch.setattr(
        TSC,
        "select",
        lambda *args, **kwargs: Selection(
            base="main", tests=[Selected(path, "reads docs/guide.md") for path in readers]
        ),
    )
    return TSC._selected(
        Config(),
        None,
        Item(id="X", kind="task", title="t", globs=["docs/**"]),
        command,
        tmp_path,
        "main",
        "a trivial change",
        1,
    )


def test_a_mixed_runner_command_runs_every_configured_suite(monkeypatch, tmp_path):
    """B6b447407d5: dropping the Go half of a compound command skips its reader test."""
    scope = _reader_scope(
        "pytest -q && go test ./...",
        ["tests/test_reader.py", "reader/docs_test.go"],
        monkeypatch,
        tmp_path,
    )
    assert scope.scope == "full", (scope.scope, scope.command)
    assert scope.command == "", "the gate must run the configured command with every runner"


def test_an_unrecognised_compound_command_runs_every_configured_suite(monkeypatch, tmp_path):
    """B6b447407d5: an unknown runner may still hide a second configured suite."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    scope = _reader_scope(
        "make python-tests && make go-reader-tests",
        ["tests/test_docs.py"],
        monkeypatch,
        tmp_path,
    )
    assert scope.scope == "full", (scope.scope, scope.command)
    assert scope.command == "", "the gate must not discard the unrecognised second suite"


def test_an_unrecognised_mixed_runner_command_runs_the_configured_suite(monkeypatch, tmp_path):
    """B6b447407d5/critic e633b6a8287879e1: opaque make targets still form one suite."""
    (tmp_path / "pyproject.toml").write_text('[dependency-groups]\ndev = ["pytest"]\n')
    scope = _reader_scope(
        "make python-tests && make go-reader-tests",
        ["tests/test_reader.py"],
        monkeypatch,
        tmp_path,
    )
    assert scope.scope == "full", (scope.scope, scope.command)
    assert scope.command == "", "the gate must not replace opaque compound commands"


def test_a_go_reader_file_runs_the_go_suite_not_a_file_named_test(monkeypatch, tmp_path):
    """B6b447407d5: a Go file path is not a TestX id that `go test -run` can select."""
    scope = _reader_scope("go test ./...", ["reader/docs_test.go"], monkeypatch, tmp_path)
    assert scope.scope == "full", (scope.scope, scope.command)
    assert scope.command == "", "the gate must run its configured Go suite"


def test_an_empty_command_keeps_the_default_runner_narrowing(monkeypatch, tmp_path):
    """B6b447407d5/standards: a compound guard is not an empty default command."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    scope = _reader_scope("", ["tests/test_docs.py"], monkeypatch, tmp_path)
    assert scope.scope == "selected", (scope.scope, scope.command)
    assert scope.command == "pytest -q tests/test_docs.py", scope.command


def test_ci_scope_explains_a_mixed_suite_cannot_be_narrowed(monkeypatch, tmp_path):
    """B6b447407d5/standards: refusing a mixed command does not mean pytest is absent."""
    from ddflow.services import ci_scope as CS

    monkeypatch.setattr(CS, "tests_entry", lambda *_: "pytest -q && go test ./...")
    monkeypatch.setattr(CS, "changed_files", lambda *_: ["docs/guide.md"])
    monkeypatch.setattr(
        CS,
        "select",
        lambda *_a, **_k: Selection(
            base="main",
            changed=["docs/guide.md"],
            tests=[Selected("tests/test_docs.py", "reads docs")],
        ),
    )
    monkeypatch.setattr(CS, "always_tests", lambda *_: [])
    got = CS.plan(Config(), tmp_path, "main", requested="selected")
    assert got.scope == "full", got
    assert "cannot narrow its tests safely" in got.why, got.why


def test_an_env_wrapped_python_suite_keeps_its_narrowing(monkeypatch, tmp_path):
    """B6b447407d5: append-only flag detection must not disable the env/uv adapter."""
    (tmp_path / "tests").mkdir()  # the suite path must be an existing test location
    scope = _reader_scope(
        "env DDFLOW_DEMO_NO_REVIEWER=1 uv run pytest tests/ -q",
        ["tests/test_docs.py"],
        monkeypatch,
        tmp_path,
    )
    assert scope.scope == "selected", (scope.scope, scope.command)
    assert scope.command == "env DDFLOW_DEMO_NO_REVIEWER=1 uv run pytest -q tests/test_docs.py", (
        scope.command
    )


def test_a_python_file_is_not_a_go_test_id(monkeypatch, tmp_path):
    """B6b447407d5/standards: every file path is unsafe for Go's test-name filter."""
    scope = _reader_scope("go test ./...", ["tests/test_docs.py"], monkeypatch, tmp_path)
    assert scope.scope == "full", (scope.scope, scope.command)
    assert scope.command == "", "the gate must run its configured Go suite"


def test_mixed_suite_refusals_name_the_actual_problem(monkeypatch, tmp_path):
    """B6b447407d5/standards: every caller explains unnarrowable tests without runner guesses."""
    import contextlib
    from types import SimpleNamespace as NS

    from ddflow.api import gate_passed_failures as GPF
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.services.gates import baseline_red as BR
    from ddflow.services.gates import regression_testfix as RTF
    from ddflow.services.testselect import run_command

    command = "pytest -q && go test ./..."
    tree = NS(path=tmp_path, error="")
    monkeypatch.setattr(BR.W, "scratch_tree", lambda *_a, **_k: contextlib.nullcontext(tree))
    why = BR._run_chunks(
        tmp_path,
        "1" * 40,
        NS(command=command),
        ["tests/test_docs.py"],
        lambda *_: ("", {}),
        0,
        tmp_path,
    )
    assert "cannot narrow" in why, why

    _, why = GPF.apply(
        tmp_path,
        None,
        NS(worktree=""),
        "unit_tests",
        NS(cwd="", command=command),
        "passed",
        {"failed_tests": ["tests/test_docs.py"]},
        None,
    )
    assert "cannot narrow" in why, why

    monkeypatch.setattr(RO.W, "default_branch", lambda *_: "main")
    monkeypatch.setattr(RO.W, "rev", lambda *_: "1" * 40)
    monkeypatch.setattr(RO.W, "scratch_tree", lambda *_a, **_k: contextlib.nullcontext(tree))
    gate = NS(is_command_gate=True, command=command)
    with RO.runner(
        tmp_path, Config(), {"B1": ["tests/test_docs.py"]}, gates={"unit_tests": gate}
    ) as recheck:
        got = recheck("B1", "tests/test_docs.py")
    assert got.status == "unavailable"
    assert "cannot narrow" in got.detail, got.detail

    restored, fixed = tmp_path / "restored", tmp_path / "fixed"
    restored.mkdir()
    fixed.mkdir()
    (fixed / "a.py").write_text("guarded\n", encoding="utf-8")
    (restored / "a.py").write_text("unguarded\n", encoding="utf-8")
    tools = RTF.Tools(
        merge_tree=lambda *_: contextlib.nullcontext((restored, None)),
        command_for=run_command,
        code_root=tmp_path,
    )
    outcome, ev = RTF._by_mutation(
        tmp_path,
        Config(),
        fixed,
        "1" * 40,
        ["tests/test_docs.py"],
        NS(command=command),
        ["a.py"],
        {"file": "a.py", "old": "guarded", "new": "unguarded"},
        {},
        tools,
    )
    assert outcome == RTF.REGRESSION_COULD_NOT_RUN
    assert "cannot narrow" in ev["reason"], ev["reason"]
