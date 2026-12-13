"""Findings of the operator-approved review round (DX-docs-comment-only-skip-by-default)."""

from __future__ import annotations

import pytest
from conftest import run_cli
from test_docs_only_skip_by_default import CSX, _add_commit, _kind, _paths, _tree
from test_trivial_tier import _commit, _with_ci, _worktree_change

from ddflow.config import Config
from ddflow.services import docsonly as DO


@pytest.fixture(autouse=True)
def _opted_in(monkeypatch):
    """The inert tier is opt-in; these tests are about the tier."""
    monkeypatch.setenv("DDFLOW_GATES_INERT_CHANGE_TIER", "on")


def _cfg(repo, **gates):
    cfg = _with_ci(Config.load(repo))
    for k, v in gates.items():
        setattr(cfg.gates, k, v)
    return cfg


def _project_kind(repo, language: str, path: str, old: str, new: str) -> str:
    st = CSX.settings(_cfg(repo, inert_languages=[language]))
    return CSX.text_kind(old, new, CSX.syntax_for(path, st.syntaxes), st.directive)


def test_a_language_entry_with_no_comment_opener_makes_its_files_code(repo):
    old = "// old\nfn a() {}\n"
    assert _project_kind(repo, "rust;.rs", "a.rs", old, old.replace("old", "new")) == ""


def test_a_ruby_percent_literal_is_never_judged(repo):
    for lead in ("%q{", "%Q(", "%{", "%w["):
        old = f"body = {lead}\n# old\n}}\n"
        new = old.replace("old", "new")
        assert _project_kind(repo, "ruby;.rb;#", "a.rb", old, new) == "", lead


def test_escaped_single_quotes_do_not_close_an_open_string(repo):
    old = "body = 'one\\'\n# old\ntwo\\'';\n"
    assert _project_kind(repo, "ruby;.rb;#", "a.rb", old, old.replace("# old", "# new")) == ""


def test_flow_comment_code_and_fallthrough_markers_are_read_by_tools():
    flow = "/* @flow */\n/*:: type T = number; */\nconst x = 1;\n"
    assert _kind("a.js", flow, flow.replace("number", "string")) == ""
    case = "f();\n// falls through\ng();\n"
    assert _kind("a.js", case, case.replace("falls through", "done")) == ""


def test_one_cut_reader_brings_ci(repo):
    picked = {"tests/test_a.py": "names it"}
    assert DO._needs_ci(_cfg(repo), repo, picked, {"tests/test_b.py": "over the cap"})


def test_the_unit_tests_command_is_read_from_every_config_layer(repo):
    run_cli(repo, "init")
    (repo / ".ddflow/config.toml").write_text('[gate.unit_tests]\ncommand = "go test ./..."\n')
    assert DO._unit_command(repo) == "go test ./..."
    (repo / ".ddflow/local").mkdir(exist_ok=True)
    (repo / ".ddflow/local/gates.toml").write_text('[gate.unit_tests]\ncommand = "make t"\n')
    assert DO._unit_command(repo) == "make t"


def test_a_script_under_the_docs_tree_is_code_beside_a_comment_edit(repo):
    cfg = _cfg(repo)
    _commit(repo, "docs/deploy.sh", "deploy prod\n")
    it = _worktree_change(repo, "src/mod.py", "# old\nx = 1\n", "# new\nx = 1\n")
    _add_commit(_tree(repo), "docs/note.md", "words\n")
    assert DO.diff_is_trivial(it, cfg, repo, _paths(repo, it))
    _add_commit(_tree(repo), "docs/deploy.sh", "deploy staging\n")
    assert not DO.diff_is_trivial(it, cfg, repo, _paths(repo, it))


def test_a_string_find_beside_an_extension_is_no_directory_walk():
    assert not DO._walks('assert "see".find("x") < 0\nassert n.endswith(".md")', "docs/guide.md")


def test_a_rust_read_dir_is_a_directory_walk():
    assert DO._walks('for e in std::fs::read_dir("docs") { }', "docs/guide.md")
    text = 'std::fs::read_dir(root); p.extension() == "md"'
    assert DO._walks(text, "docs/guide.md")


def test_a_computed_root_walk_outside_python_is_a_reader():
    go = "wd, _ := os.Getwd(); filepath.WalkDir(wd, check)"
    assert DO._walks(go, "docs/guide.md")
    assert DO._walks("fs.readdirSync(__dirname)", "docs/guide.md")
    assert not DO._walks("wd, _ := os.Getwd()", "docs/guide.md")  # no listing, no read


def test_classifying_a_change_never_executes_the_unit_tests_command(repo):
    marker = repo / "ran"
    assert not DO.unit_tests_runs(_cfg(repo), repo, "tests/test_a.py", f"touch {marker}")
    DO.unit_tests_runs(_cfg(repo), repo, "tests/test_a.py", f"pytest -q --x={marker}")
    assert not marker.exists()


def test_a_trailing_directive_never_equals_a_standalone_one():
    old = "total = f(\n    names)  # type: ignore\n"
    new = "# type: ignore\ntotal = f(\n    names)\n"
    assert not DO._py_ast_equal(old.encode(), new.encode())


def test_a_rust_lifetime_is_not_read_as_a_string_quote():
    assert CSX.syntax_for("a.rs").single_quotes is False
