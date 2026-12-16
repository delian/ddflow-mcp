"""Findings of review round 15 (DX-docs-comment-only-skip-by-default): each failed before its
fix, and each answer fails safe."""

from __future__ import annotations

import ast
import shutil
from pathlib import Path

import pytest
from conftest import run_cli
from test_docs_only_round13 import _cfg, _project_kind
from test_docs_only_skip_by_default import _add_commit, _state, _tree
from test_trivial_tier import _commit

from ddflow.services import docsonly as DO

ALWAYS = True  #: one test reads the whole package source
ROOT = Path(__file__).resolve().parents[1]
GO_READER = 'package t\n\nfunc TestDoc(t *testing.T) { os.ReadFile("docs/guide.md") }\n'


@pytest.fixture(autouse=True)
def _opted_in(monkeypatch):
    """The inert tier is opt-in; these tests are about the tier."""
    monkeypatch.setenv("DDFLOW_GATES_INERT_CHANGE_TIER", "on")


def _docs_task(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "docs/**")
    assert run_cli(repo, "claim", "T1", agent="a1")[0] == 0
    _add_commit(_tree(repo), "docs/guide.md", "words\n")
    return _state(repo).items["T1"]


def test_a_doc_pipeline_that_already_tests_still_gets_ci_for_a_reader_only_ci_runs(repo):
    _commit(repo, "tests/docs_test.go", GO_READER)
    item = _docs_task(repo)
    cfg = _cfg(repo)
    pipe = DO._with_readers(item, cfg, repo, ["docs/guide.md"], ["unit_tests", "merge"])
    assert pipe == ["unit_tests", "ci", "merge"]


def test_a_doc_pipeline_with_no_reader_is_left_alone(repo):
    item = _docs_task(repo)
    for pipe in (["unit_tests", "merge"], ["docs", "merge"]):
        assert DO._with_readers(item, _cfg(repo), repo, ["docs/guide.md"], pipe) == pipe


def test_a_missing_worktree_cannot_say_nothing_reads_the_change(repo):
    item = _docs_task(repo)
    shutil.rmtree(_tree(repo))
    pipe = DO._with_readers(item, _cfg(repo), repo, ["docs/guide.md"], ["docs", "merge"])
    assert pipe == ["docs", "unit_tests", "ci", "merge"]


def test_every_status_that_reads_a_diff_passes_the_repository():
    """Without `repo` no reader of a changed document is looked for."""
    missing = []
    for path in sorted((ROOT / "ddflow").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "status":
                given = {k.arg for k in node.keywords}
                if "diff" in given and "repo" not in given:
                    missing.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert not missing, missing


@pytest.mark.parametrize("lead", ["$$", "$body$"])
def test_a_dollar_quoted_string_is_never_judged(repo, lead):
    old = f"SELECT {lead}\n-- old\n{lead};\n"
    new = old.replace("old", "new")
    assert _project_kind(repo, "sql;.sql;--;/*|*/", "a.sql", old, new) == ""


def test_a_lua_long_string_is_never_judged(repo):
    old = "s = [==[\n-- old\n]==]\n"
    assert _project_kind(repo, "lua;.lua;--", "a.lua", old, old.replace("old", "new")) == ""


def test_a_changed_shebang_is_code(repo):
    old = "#!/bin/sh\nfalse\necho ok\n"
    new = old.replace("/bin/sh", "/bin/sh -e")
    assert _project_kind(repo, "sh;.sh;#", "check.sh", old, new) == ""


def test_a_cpp_computed_root_directory_walk_reads_a_changed_code_file(repo):
    """B-inert-cpp-source-walk: a source scan must survive a comment-only edit's selection."""
    _commit(repo, "src/lib.cpp", "// comment\nint answer() { return 42; }\n")
    _commit(
        repo,
        "tests/source_test.cpp",
        "#include <filesystem>\n"
        "void source_files_compile() {\n"
        "    const auto root = std::filesystem::current_path();\n"
        "    for (const auto &entry : std::filesystem::directory_iterator(root)) {\n"
        "        (void)entry;\n"
        "    }\n"
        "}\n",
    )

    picked, cut = DO.tests_reading(_cfg(repo), repo, ["src/lib.cpp"])

    assert "tests/source_test.cpp" in picked, (picked, cut)


def test_a_posix_computed_root_directory_walk_is_a_reader():
    """B-inert-cpp-source-walk: pre-C++17 tests use the same computed-root idiom."""
    text = (
        "char buf[4096];\n"
        "getcwd(buf, sizeof buf);\n"
        "DIR *dir = opendir(buf);\n"
        "while (auto *entry = readdir(dir)) { (void)entry; }\n"
    )

    assert DO._walks(text, "src/lib.cpp")


def test_an_unrelated_getcwd_does_not_make_a_literal_directory_walk_a_reader():
    """B-inert-cpp-source-walk: cwd save/restore beside a fixture scan is unrelated."""
    text = (
        "static char *orig_cwd;\n"
        "void setUp(void) { orig_cwd = getcwd(NULL, 0); }\n"
        "void tearDown(void) { chdir(orig_cwd); free(orig_cwd); }\n"
        "void test_fixture(void) {\n"
        '    DIR *d = opendir("tests/fixtures/config");\n'
        "    while (readdir(d)) {}\n"
        "}\n"
    )

    assert not DO._walks(text, "src/lib.cpp")
