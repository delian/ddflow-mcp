"""Confirmed review findings of the inert tier (DX-docs-comment-only-skip-by-default)."""

from __future__ import annotations

import pytest
from conftest import run_cli
from test_docs_only_skip_by_default import CSX, _add_commit, _kind, _status, _tree
from test_trivial_tier import _commit, _with_ci

from ddflow.config import Config
from ddflow.services import docsonly as DO
from ddflow.services.docsonly import _py_ast_equal, _walks

READS_GUIDE = 'from pathlib import Path\n\n\ndef test_g():\n    Path("docs/guide.md").read_text()\n'


@pytest.fixture(autouse=True)
def _opted_in(monkeypatch):
    """The inert tier is opt-in; these tests are about the tier."""
    monkeypatch.setenv("DDFLOW_GATES_INERT_CHANGE_TIER", "on")


def _cfg(repo, **gates):
    cfg = _with_ci(Config.load(repo))
    for k, v in gates.items():
        setattr(cfg.gates, k, v)
    return cfg


def _doc_change(repo):
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "docs/**")
    assert run_cli(repo, "claim", "T1", agent="a1")[0] == 0
    _add_commit(_tree(repo), "docs/guide.md", "words\n")


def test_the_project_declares_its_own_tests_and_withdraws_builtin_ones(repo):
    _commit(repo, "scripts/check_docs.py", 'open("docs/guide.md")\n')
    _commit(repo, "tests/test_g.py", READS_GUIDE)
    paths = ["docs/guide.md"]
    assert set(DO.tests_reading(_cfg(repo), repo, paths)[0]) == {"tests/test_g.py"}
    cfg = _cfg(repo, inert_test_paths=["scripts/check_*.py", "!tests/test_g.py"])
    assert set(DO.tests_reading(cfg, repo, paths)[0]) == {"scripts/check_docs.py"}


def test_a_declared_check_script_brings_ci_for_the_doc_it_reads(repo):
    run_cli(repo, "init")
    _commit(repo, "scripts/check_docs.py", 'open("docs/guide.md")\n')
    _doc_change(repo)
    pipe = _status(repo, _cfg(repo, inert_test_paths=["scripts/check_*.py"])).pipeline
    assert "ci" in pipe, pipe


def test_a_malformed_test_path_list_turns_the_tier_off(repo):
    assert CSX.settings(_cfg(repo, inert_test_paths="checks/**")).tier == "off"
    assert CSX.settings(_cfg(repo, inert_test_paths=[3])).tier == "off"


def test_a_reader_the_unit_tests_command_cannot_run_brings_ci(repo):
    run_cli(repo, "init")
    (repo / ".ddflow/gates.toml").write_text('[gate.unit_tests]\ncommand = "go test ./..."\n')
    _commit(repo, "tests/test_g.py", READS_GUIDE)
    _doc_change(repo)
    pipe = _status(repo, _cfg(repo)).pipeline
    assert "unit_tests" in pipe and "ci" in pipe, pipe


def test_an_edited_test_helper_is_not_a_test_to_run(repo):
    _commit(repo, "tests/helpers.py", "X = 1\n")
    assert DO.tests_reading(_cfg(repo), repo, ["tests/helpers.py"]) == ({}, {})


def test_a_bare_dot_is_no_directory_walk():
    assert not _walks('Path("tests").glob("*.py"); ".".join(x)', "docs/guide.md")
    assert not _walks('run("git add ."); os.listdir(d)', "docs/guide.md")
    assert _walks('for n in os.listdir("."): pass', "README.md")
    assert _walks('for p in Path(".").rglob("*"): pass', "docs/guide.md")


def test_indented_doc_code_with_mixed_whitespace_is_never_trivial():
    for lead in ("///\t\t", "/// \t", "//!\t "):
        old = f"{lead}assert_eq!(1, 1);\nfn a() {{}}\n"
        assert _kind("a.rs", old, old.replace("1);", "2);")) == "", repr(lead)
    block = "/**\n    assert_eq!(1, 1);\n*/\nfn a() {}\n"
    assert _kind("a.rs", block, block.replace("1);", "2);")) == ""


def test_any_uncompilable_directive_pattern_turns_the_tier_off(repo):
    for bad in ("a{4294967296}", "(" * 5000 + ")" * 5000):
        assert CSX.settings(_cfg(repo, inert_directives=[bad])).tier == "off"


def test_a_heredoc_in_a_project_language_is_never_judged(repo):
    st = CSX.settings(_cfg(repo, inert_languages=["ruby;.rb;#"]))
    old = "body = <<~TEXT\n# old\nTEXT\n"
    syn = CSX.syntax_for("a.rb", st.syntaxes)
    assert CSX.text_kind(old, old.replace("old", "new"), syn, st.directive) == ""


def test_a_jsdoc_type_tag_is_read_by_the_type_checker():
    old = "/** @type {number} */\nlet x;\n"
    assert _kind("a.js", old, old.replace("number", "string")) == ""


def test_a_directive_does_not_follow_a_docstring_that_comes_or_goes():
    for old, new in (
        ('"""d""" # type: ignore\nx: int = "s"\n', 'x: int = "s" # type: ignore\n'),
        (
            'def f():\n    """d""" # type: ignore\n    x: int = "s"\n',
            'def f():\n    x: int = "s" # type: ignore\n',
        ),
        (
            'def f():\n    x: int = "s" # type: ignore\n',
            'def f():\n    """d""" # type: ignore\n    x: int = "s"\n',
        ),
    ):
        assert not _py_ast_equal(old.encode(), new.encode(), docstrings=True), old


def test_a_lone_docstring_module_still_compares():
    body = 'class A:\n    """one"""\n'
    assert _py_ast_equal(body.encode(), body.replace("one", "two").encode(), docstrings=True)


def test_every_reader_cut_at_the_budget_brings_ci(repo):
    assert DO._needs_ci(_cfg(repo), repo, {}, {"tests/test_g.py": "over the cap"})


def test_a_walk_that_filters_by_suffix_from_a_computed_root_is_a_reader():
    text = 'for p in ROOT.glob("**/*"):\n    if p.suffix == ".md": p.read_text()\n'
    assert _walks(text, "docs/guide.md")
