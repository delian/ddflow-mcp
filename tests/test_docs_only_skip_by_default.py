"""DX-docs-comment-only-skip-by-default: a change that cannot alter behaviour (documents,
comments, docstrings, formatting, ddflow's own event log) triggers no whole-suite ci, no cross-
family review and no test run -- unless a test READS what changed (lesson L0fcf86afa6), and then
exactly the tests that read it run."""

from __future__ import annotations

import subprocess

from conftest import run_cli
from test_trivial_tier import _commit, _state, _with_ci, _worktree_change

from ddflow.config import Config
from ddflow.core.model import Item
from ddflow.infra import worktree as W
from ddflow.services import completion as CO
from ddflow.services import gates as G
from ddflow.services import testscope as TSC
from ddflow.services.docsonly import diff_is_docs_only, diff_is_trivial


def _paths(repo, it):
    return CO.changed_paths(repo, it)


def _tree(repo):
    return W.load_path(repo, _state(repo).items["T1"].worktree)


def _scope(repo, cfg):
    st = _state(repo)
    return TSC.unit_tests_scope(cfg, st, st.items["T1"], "pytest tests/ -q", _tree(repo))


def _status(repo, cfg):
    it = _state(repo).items["T1"]
    return G.status(_state(repo), cfg, "T1", None, diff=lambda: _paths(repo, it), repo=repo)


def _add_commit(tree, path: str, content: str) -> None:
    f = tree / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(content)
    subprocess.run(["git", "-C", str(tree), "add", path], check=True)
    subprocess.run(["git", "-C", str(tree), "commit", "-qm", "more"], check=True)


DOC_OLD = 'def f():\n    """Old words."""\n    return 1\n'
DOC_NEW = 'def f():\n    """New words, longer."""\n    return 1\n'


def test_a_docstring_only_change_is_trivial(repo):
    cfg = _with_ci(Config.load(repo))
    it = _worktree_change(repo, "src/mod.py", DOC_OLD, DOC_NEW)
    assert diff_is_trivial(it, cfg, repo, _paths(repo, it))
    s = _status(repo, cfg)
    assert "ci" not in s.pipeline and "critic" not in s.pipeline, s.pipeline


def test_a_docstring_edit_that_changes_code_is_not_trivial(repo):
    cfg = _with_ci(Config.load(repo))
    it = _worktree_change(repo, "src/mod.py", DOC_OLD, DOC_NEW.replace("return 1", "return 2"))
    assert not diff_is_trivial(it, cfg, repo, _paths(repo, it))


def test_removing_a_docstring_is_trivial_and_a_new_function_is_not(repo):
    cfg = _with_ci(Config.load(repo))
    it = _worktree_change(repo, "src/mod.py", DOC_OLD, "def f():\n    return 1\n")
    assert diff_is_trivial(it, cfg, repo, _paths(repo, it))
    tree = _tree(repo)
    _add_commit(tree, "src/mod.py", "def f():\n    return 1\n\n\ndef g():\n    pass\n")
    assert not diff_is_trivial(it, cfg, repo, _paths(repo, it))


def test_docs_beside_a_comment_only_change_is_trivial(repo):
    cfg = _with_ci(Config.load(repo))
    it = _worktree_change(repo, "src/mod.py", "x = 1\n# a\n", "x = 1\n# b\n")
    _add_commit(_tree(repo), "docs/note.md", "hello\n")
    assert diff_is_trivial(it, cfg, repo, _paths(repo, it))
    assert "ci" not in _status(repo, cfg).pipeline


def test_docs_beside_a_logic_change_is_not_trivial(repo):
    cfg = _with_ci(Config.load(repo))
    it = _worktree_change(repo, "src/mod.py", "x = 1\n", "x = 2\n")
    _add_commit(_tree(repo), "docs/note.md", "hello\n")
    assert not diff_is_trivial(it, cfg, repo, _paths(repo, it))


def test_an_event_log_only_change_is_docs_only(cfg):
    it = Item(id="X", kind="task", title="t", globs=["src/**"])
    assert diff_is_docs_only(it, cfg, [".ddflow/events/a.jsonl"])
    assert diff_is_docs_only(it, cfg, [".ddflow/events/a.jsonl", "docs/a.md"])
    assert not diff_is_docs_only(it, cfg, [".ddflow/events/a.jsonl", "src/a.py"])
    assert diff_is_docs_only(it, cfg, [".ddflow/blobs/00/a.json"])


def test_ddflow_config_is_a_deliverable_not_docs(cfg):
    """`.ddflow/gates.toml` and `config.toml` change how gates run: never docs-only."""
    it = Item(id="X", kind="task", title="t", globs=["src/**"])
    assert not diff_is_docs_only(it, cfg, [".ddflow/gates.toml"])
    assert not diff_is_docs_only(it, cfg, [".ddflow/config.toml", "docs/a.md"])


def test_a_comment_only_change_no_test_reads_runs_no_test(repo):
    """Before: 'no test reaches its change' fell through to the WHOLE suite."""
    cfg = Config.load(repo)
    _worktree_change(repo, "src/mod.py", "x = 1\n# a\n", "x = 1\n# b\n")
    sc = _scope(repo, cfg)
    assert sc.scope == "covered", (sc.scope, sc.why)
    assert "no-behavior-change" in sc.covered_by + sc.why


def test_a_comment_only_change_runs_only_the_tests_that_read_the_file(repo):
    cfg = Config.load(repo)
    _commit(repo, "tests/test_mod.py", "from src import mod\n\n\ndef test_a():\n    assert mod\n")
    _commit(
        repo,
        "tests/test_reads.py",
        'from pathlib import Path\n\n\ndef test_b():\n    Path("src/mod.py").read_text()\n',
    )
    _worktree_change(repo, "src/mod.py", "x = 1\n# a\n", "x = 1\n# b\n")
    sc = _scope(repo, cfg)
    assert sc.scope == "selected", (sc.scope, sc.why)
    assert [t.path for t in sc.tests] == ["tests/test_reads.py"], sc.tests


def test_a_docstring_only_change_still_runs_the_tests_it_reaches(repo):
    cfg = Config.load(repo)
    _commit(repo, "tests/test_mod.py", "from src import mod\n\n\ndef test_a():\n    assert mod\n")
    _worktree_change(repo, "src/mod.py", DOC_OLD, DOC_NEW)
    sc = _scope(repo, cfg)
    assert sc.scope == "selected", (sc.scope, sc.why)
    assert "tests/test_mod.py" in [t.path for t in sc.tests]


def test_a_logic_change_keeps_the_whole_suite_fallback(repo):
    cfg = Config.load(repo)
    _worktree_change(repo, "src/mod.py", "x = 1\n", "x = 2\n")
    assert _scope(repo, cfg).scope == "full"


def test_a_doc_no_test_reads_owes_no_unit_tests(repo):
    cfg = _with_ci(Config.load(repo))
    run_cli(repo, "init")
    _commit(repo, "tests/test_x.py", "def test_x():\n    assert True\n")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "docs/**")
    assert run_cli(repo, "claim", "T1", agent="a1")[0] == 0
    _add_commit(_tree(repo), "docs/guide.md", "words\n")
    pipe = _status(repo, cfg).pipeline
    assert "unit_tests" not in pipe and "ci" not in pipe, pipe


def test_a_doc_a_test_reads_owes_the_tests_that_read_it(repo):
    """Lesson L0fcf86afa6: a docs edit can break main when a test reads the file."""
    cfg = _with_ci(Config.load(repo))
    run_cli(repo, "init")
    _commit(
        repo,
        "tests/test_guide.py",
        'from pathlib import Path\n\n\ndef test_g():\n    Path("docs/guide.md").read_text()\n',
    )
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "docs/**")
    assert run_cli(repo, "claim", "T1", agent="a1")[0] == 0
    _add_commit(_tree(repo), "docs/guide.md", "words\n")
    s = _status(repo, cfg)
    assert "unit_tests" in s.pipeline and "ci" not in s.pipeline, s.pipeline
    assert "rubber_duck" not in s.pipeline and "critic" not in s.pipeline
    sc = _scope(repo, cfg)
    assert sc.scope == "selected", (sc.scope, sc.why)
    assert [t.path for t in sc.tests] == ["tests/test_guide.py"]


def test_dropping_a_lint_suppression_comment_is_not_trivial(repo):
    """A `# noqa` or `# type: ignore` is read by lint and the type checker: ci must run."""
    cfg = _with_ci(Config.load(repo))
    it = _worktree_change(repo, "src/mod.py", "import os  # noqa: F401\n", "import os\n")
    assert not diff_is_trivial(it, cfg, repo, _paths(repo, it))


def test_adding_a_docstring_to_an_empty_module_is_trivial(repo):
    cfg = _with_ci(Config.load(repo))
    it = _worktree_change(repo, "src/pkg/__init__.py", "", '"""Package docs."""\n')
    assert diff_is_trivial(it, cfg, repo, _paths(repo, it))


def test_moving_a_suppression_comment_between_lines_is_not_trivial(repo):
    cfg = _with_ci(Config.load(repo))
    old = "import os  # noqa: F401\nimport sys\nprint(sys)\n"
    new = "import os\nimport sys  # noqa: F401\nprint(sys)\n"
    it = _worktree_change(repo, "src/mod.py", old, new)
    assert not diff_is_trivial(it, cfg, repo, _paths(repo, it))


def test_a_test_that_reads_a_changed_test_file_runs_with_it(repo):
    cfg = Config.load(repo)
    _commit(
        repo,
        "tests/test_source.py",
        'from pathlib import Path\n\n\ndef test_s():\n    Path("tests/test_payload.py").read_text()\n',
    )
    _worktree_change(
        repo,
        "tests/test_payload.py",
        "def test_p():\n    pass  # a\n",
        "def test_p():\n    pass  # b\n",
    )
    sc = _scope(repo, cfg)
    assert sc.scope == "selected", (sc.scope, sc.why)
    assert {t.path for t in sc.tests} == {"tests/test_payload.py", "tests/test_source.py"}


# -- generic across languages: no Python syntax in the classification ----------------------------
from ddflow.services import commentsyntax as CSX  # noqa: E402

RUST_OLD = "// old note\nfn main() {\n    run();\n}\n"
RUST_NEW = "// new note\nfn main() {\n    run();\n}\n"


def _kind(path: str, old: str, new: str) -> str:
    syn = CSX.syntax_for(path)
    return CSX.text_kind(old, new, syn) if syn else ""


def test_a_whole_line_comment_edit_is_trivial_in_c_like_languages():
    for path in ("a.rs", "a.go", "a.cpp", "a.h", "a.js", "a.ts", "A.java"):
        assert _kind(path, RUST_OLD, RUST_NEW) == "comment", path


def test_a_doc_comment_edit_is_docstring_kind_not_comment():
    old = "/// Adds one.\nfn add() {}\n"
    new = "/// Adds two.\nfn add() {}\n"
    assert _kind("a.rs", old, new) == "docstring"  # a doc comment is read by doc tests
    assert _kind("a.js", "/** a */\nf()\n", "/** b */\nf()\n") == "docstring"


def test_code_trailing_comments_and_formatting_are_never_trivial_off_python():
    assert _kind("a.go", "x := 1\n", "x := 2\n") == ""
    assert _kind("a.go", "x := 1 // a\n", "x := 1 // b\n") == ""
    assert _kind("a.go", "x:=1\n", "x := 1\n") == ""
    assert _kind("a.go", "x := 1 // a\n", "x := 1 // b\n") == ""  # trailing: unreadable
    assert _kind("a.go", "x := 1\n", "x  :=  1\n") == ""  # format-only: not proven
    assert _kind("a.rs", "fn a() {}\n", "fn a() {}\nfn b() {}\n") == ""


def test_a_block_comment_edit_is_trivial_and_code_after_it_is_not():
    assert _kind("a.c", "/* a\n b */\nint x;\n", "/* c\n d */\nint x;\n") == "comment"
    assert _kind("a.c", "/* a */ int x;\n", "/* b */ int x;\n") == ""
    assert _kind("a.c", "/* a\n b */ int x;\n", "/* a\n c */ int x;\n") == ""


def test_a_file_that_may_hold_a_multiline_string_is_not_judged():
    old = "let s = `\n// not a comment\n`;\n"
    new = "let s = `\n// a changed line\n`;\n"
    assert _kind("a.js", old, new) == ""
    assert _kind("a.rs", 'let s = "\n// x\n";\n', 'let s = "\n// y\n";\n') == ""


def test_a_tool_read_comment_is_never_trivial_in_any_language():
    assert _kind("a.go", "//go:generate a\nfunc f() {}\n", "//go:generate b\nfunc f() {}\n") == ""
    assert _kind("a.js", "// eslint-disable-next-line\nf()\n", "f()\n") == ""
    assert _kind("a.cpp", "// NOLINT\nf();\n", "f();\n") == ""


def test_an_unknown_language_is_code_never_trivial(repo):
    cfg = _with_ci(Config.load(repo))
    it = _worktree_change(repo, "src/mod.rb", "x = 1\n# a\n", "x = 1\n# b\n")
    assert CSX.syntax_for("src/mod.rb") is None
    assert not diff_is_trivial(it, cfg, repo, _paths(repo, it))


def test_a_rust_comment_edit_runs_the_trivial_tier_end_to_end(repo):
    cfg = _with_ci(Config.load(repo))
    it = _worktree_change(repo, "src/lib.rs", RUST_OLD, RUST_NEW)
    assert diff_is_trivial(it, cfg, repo, _paths(repo, it))
    pipe = _status(repo, cfg).pipeline
    assert "ci" not in pipe and "critic" not in pipe, pipe
    sc = _scope(repo, Config.load(repo))
    assert sc.scope == "covered", (sc.scope, sc.why)


def test_a_go_test_that_names_a_changed_doc_is_found_without_pytest_names(repo):
    cfg = _with_ci(Config.load(repo))
    run_cli(repo, "init")
    _commit(
        repo,
        "pkg/doc_check_test.go",
        'package pkg\n\nfunc TestDoc(t *testing.T) { os.ReadFile("docs/guide.md") }\n',
    )
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "docs/**")
    assert run_cli(repo, "claim", "T1", agent="a1")[0] == 0
    _add_commit(_tree(repo), "docs/guide.md", "words\n")
    assert "unit_tests" in _status(repo, cfg).pipeline


def test_code_hidden_after_a_block_closer_is_never_comment():
    one = "/* h\n*/ int x = 1; /* t */\nint main(void) { return x; }\n"
    assert _kind("x.c", one, one.replace("x = 1", "x = 2")) == ""
    assert (
        _kind("a.c", "/* keep */ const L = 10;\nint l;\n", "/* keep */ const L = 20;\nint l;\n")
        == ""
    )
    assert _kind("a.c", "/*\n*/\nx = 1\n", "/*\n*/ x = 2 /* pad */\nx = 1\n") == ""


def test_a_go_cgo_preamble_is_code():
    src = 'package p\n/*\nstatic int answer(void) { return 41; }\n*/\nimport "C"\n'
    assert _kind("a.go", src, src.replace("41", "42")) == ""


def test_a_moved_suppression_is_not_trivial_in_any_language():
    old = "// eslint-disable-next-line no-unused-vars\nvar a;\nvar b;\n"
    new = "var a;\n// eslint-disable-next-line no-unused-vars\nvar b;\n"
    assert _kind("a.js", old, new) == ""
    gap = "// eslint-disable-next-line x\n// note\nvar a;\n"
    assert _kind("a.js", "// eslint-disable-next-line x\nvar a;\n", gap) == ""


def test_raw_and_verbatim_strings_are_never_judged():
    assert _kind("a.rs", 'let s = r##"\n// x\n"##;\n', 'let s = r##"\n// y\n"##;\n') == ""
    assert _kind("a.cs", 's = @"\n// a\n";\n', 's = @"\n// b\n";\n') == ""


def test_a_python_suppression_moved_between_statements_is_not_trivial(repo):
    cfg = _with_ci(Config.load(repo))
    old = "import os  # noqa: F401\n\n\ndef f():\n    import os\n    return os.name\n"
    new = "import os\n\n\ndef f():\n    import os  # noqa: F401\n    return os.name\n"
    it = _worktree_change(repo, "src/mod.py", old, new)
    assert not diff_is_trivial(it, cfg, repo, _paths(repo, it))


def test_a_data_or_doc_file_under_a_test_like_name_is_not_a_test_to_run(repo):
    from ddflow.services.docsonly import tests_reading

    cfg = Config.load(repo)
    _commit(repo, "docs/spec/overview.md", "x\n")
    picked, _ = tests_reading(
        cfg, repo, ["docs/spec/overview.md", "tests/data/g.json", "docs/api.spec.md"]
    )
    assert picked == {}


def test_a_backslash_spliced_comment_and_a_go_line_directive_are_never_trivial():
    assert _kind("a.c", "// hidden \\\nint x;\n", "// hidden\nint x;\n") == ""
    assert _kind("a.go", '//line foo:10\npanic("x")\n', '//line foo:20\npanic("x")\n') == ""


def test_a_byte_string_continued_over_lines_is_never_judged():
    assert _kind("a.rs", 'let s = b"abc\n// data\n";\n', 'let s = b"abc\n// other\n";\n') == ""


def test_a_non_python_reader_runs_the_projects_own_command_not_a_pytest_path(repo):
    cfg = Config.load(repo)
    _commit(
        repo,
        "pkg/doc_check_test.go",
        'package pkg\n\nfunc TestDoc(t *testing.T) { os.ReadFile("docs/guide.md") }\n',
    )
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "docs/**")
    run_cli(repo, "init")
    assert run_cli(repo, "claim", "T1", agent="a1")[0] == 0
    _add_commit(_tree(repo), "docs/guide.md", "words\n")
    st = _state(repo)
    sc = TSC.unit_tests_scope(cfg, st, st.items["T1"], "go test ./...", _tree(repo))
    assert sc.scope == "full", (sc.scope, sc.why)  # not the inert no-run scope
    pipe = _status(repo, _with_ci(cfg)).pipeline
    assert "unit_tests" in pipe and "ci" in pipe, pipe  # ci is what runs a Go reader


def test_a_cgo_import_in_any_spelling_is_never_judged():
    pre = "/*\nstatic int answer(void) { return 41; }\n*/\n"
    for imp in ('import\t"C"\n', 'import (\n\t"C"\n)\n', 'import  "C"\n'):
        src = "package p\n" + pre + imp
        assert _kind("a.go", src, src.replace("41", "42")) == "", imp


def test_a_short_doc_name_a_test_spells_is_found():
    from ddflow.services.docsonly import _names

    assert _names('assert "db.md" in index', "docs/db.md")
    assert not _names("a.h", "docs/a")  # two characters: a path or nothing
    assert _names("(Path('docs') / 'FAQ').read_text()", "docs/FAQ")


def test_a_directive_moved_from_trailing_to_own_line_is_not_trivial_even_with_trailing_space(repo):
    cfg = _with_ci(Config.load(repo))
    old = "x = 1\n# noqa  \ny = 2\n"
    new = "x = 1  # noqa  \ny = 2\n"
    it = _worktree_change(repo, "src/mod.py", old, new)
    assert not diff_is_trivial(it, cfg, repo, _paths(repo, it))


def test_a_go_block_form_line_directive_is_never_trivial():
    old = '/*line foo.go:10*/\npanic("x")\n'
    assert _kind("a.go", old, old.replace(":10", ":20")) == ""


def test_a_raw_string_cgo_import_and_a_plain_go_c_literal_both_fail_closed():
    pre = "/*\nstatic int answer(void) { return 41; }\n*/\n"
    src = "package p\n" + pre + "import `C`\n"
    assert _kind("a.go", src, src.replace("41", "42")) == ""  # backtick: multi-line-string marker
    lit = 'package p\nvar g = "C"\n// old\n'
    assert _kind("a.go", lit, lit.replace("old", "new")) == ""  # over-vetoed: runs tests, safe


def test_an_escaped_backslash_before_a_quote_does_not_hide_an_open_string():
    src = 'fn f() {\n    let _a = "\\\\"; let _s = "first\n// old\nlast"; let _b = "\\\\";\n}\n'
    assert _kind("a.rs", src, src.replace("old", "new")) == ""


def test_checkstyle_and_swift_tools_comments_are_tool_read():
    assert _kind("A.java", "// CHECKSTYLE:OFF\nint a;\n", "// CHECKSTYLE:ON\nint a;\n") == ""
    assert (
        _kind(
            "a.swift",
            "// swift-tools-version:5.7\nlet a = 1\n",
            "// swift-tools-version:5.9\nlet a = 1\n",
        )
        == ""
    )


def test_a_python_suppression_keeps_its_statement_whatever_the_token_count(repo):
    cfg = _with_ci(Config.load(repo))
    old = "def f():\n    a = (((1)))  # noqa\n    b = 'xyzw'\n    return b\n"
    new = "def f():\n    a = 1\n    b = 'x' 'y' 'z' 'w'  # noqa\n    return b\n"
    it = _worktree_change(repo, "src/mod.py", old, new)
    assert not diff_is_trivial(it, cfg, repo, _paths(repo, it))


def test_a_test_that_globs_the_docs_tree_is_found_for_a_changed_doc(repo):
    cfg = _with_ci(Config.load(repo))
    run_cli(repo, "init")
    _commit(
        repo,
        "tests/test_all_docs.py",
        'from pathlib import Path\n\n\ndef test_all():\n    for p in Path("docs").rglob("*.md"):\n        p.read_text()\n',
    )
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "docs/**")
    assert run_cli(repo, "claim", "T1", agent="a1")[0] == 0
    _add_commit(_tree(repo), "docs/x.md", "words\n")
    assert "unit_tests" in _status(repo, cfg).pipeline


def test_comment_edits_must_keep_every_line_where_it_is():
    assert (
        _kind(
            "a.c",
            'int x;\n_Static_assert(__LINE__ == 2, "b");\n',
            '// n\nint x;\n_Static_assert(__LINE__ == 2, "b");\n',
        )
        == ""
    )
    old = "// +build ignore\n\npackage p\n"
    assert _kind("a.go", old, "// +build ignore\n// note\npackage p\n") == ""
    assert _kind("a.go", "// a\nfunc f() {}\n", "// b\nfunc f() {}\n") == "comment"


def test_unicode_escapes_and_executed_doc_examples_are_never_trivial():
    old = "class A {\n// harmless\n}\n"
    assert _kind("A.java", old, "class A {\n// \\u000a static {}\n}\n") == ""
    rs = "/// ```\n/// assert!(true);\n/// ```\nfn a() {}\n"
    assert _kind("a.rs", rs, rs.replace("true", "false")) == ""


def test_a_scalastyle_comment_and_a_root_walking_test(repo):
    assert _kind("a.scala", "// scalastyle:off\nval a = 1\n", "// scalastyle:on\nval a = 1\n") == ""
    from ddflow.services.docsonly import _walks

    assert _walks('for p in Path(".").rglob("*.md"): pass', "docs/guide/x.md")


def test_a_python_suppression_moved_inside_one_statement_is_not_trivial(repo):
    cfg = _with_ci(Config.load(repo))
    old = "x = (\n    missing  # noqa: F821\n)\n"
    new = "x = (  # noqa: F821\n    missing\n)\n"
    it = _worktree_change(repo, "src/mod.py", old, new)
    assert not diff_is_trivial(it, cfg, repo, _paths(repo, it))


def test_a_python_doctest_docstring_edit_is_not_trivial(repo):
    cfg = _with_ci(Config.load(repo))
    old = 'def f():\n    """\n    >>> f()\n    1\n    """\n    return 1\n'
    it = _worktree_change(repo, "src/mod.py", old, old.replace("f()\n    1", "f()\n    2"))
    assert not diff_is_trivial(it, cfg, repo, _paths(repo, it))


def test_a_suppression_moved_between_decorator_lines_is_not_trivial(repo):
    cfg = _with_ci(Config.load(repo))
    old = "@a.get('/x')  # noqa: E501\n@cache(1)\ndef f():\n    return 1\n"
    new = "@a.get('/x')\n@cache(1)  # noqa: E501\ndef f():\n    return 1\n"
    it = _worktree_change(repo, "src/mod.py", old, new)
    assert not diff_is_trivial(it, cfg, repo, _paths(repo, it))


def test_a_format_only_python_change_runs_the_no_test_path(repo):
    """Format-only code is kind "comment": it routes to the inert scope like a comment edit."""
    cfg = _with_ci(Config.load(repo))
    it = _worktree_change(repo, "src/mod.py", "x=1\n", "x = 1\n")
    paths = _paths(repo, it)
    assert diff_is_trivial(it, cfg, repo, paths)
    sc = _scope(repo, cfg)
    assert sc.scope == "covered", (sc.scope, sc.why)  # the no-run path, not a test selection
    assert TSC._trivial_kind(cfg, it, W.load_path(repo, _state(repo).items["T1"].worktree)) in (
        "docs",
        "comment",
    )


def test_an_edited_go_example_output_comment_is_never_trivial():
    old = "func ExampleF() {\n\tfmt.Println(f())\n\t// Output: 1\n}\n"
    assert _kind("a_test.go", old, old.replace("1", "2")) == ""
    assert _kind("a_test.go", old.replace("Output", "Unordered output"), old) == ""


def test_a_tilde_fenced_doc_example_is_never_trivial():
    old = "/// Adds.\n///\n/// ~~~rust\n/// assert_eq!(add(1, 1), 2);\n/// ~~~\nfn add() {}\n"
    assert _kind("a.rs", old, old.replace("2)", "3)")) == ""


def test_an_indented_markdown_code_block_in_a_doc_comment_is_never_trivial():
    old = "/// Adds.\n///\n///     assert_eq!(add(1, 1), 2);\nfn add() {}\n"
    assert _kind("a.rs", old, old.replace("2)", "3)")) == ""


def test_tool_read_comments_of_test_runners_and_ts_references_are_never_trivial():
    for path, a, b in (
        (
            "t.test.ts",
            "// @vitest-environment node\nit();\n",
            "// @vitest-environment jsdom\nit();\n",
        ),
        (
            "m.ts",
            '/// <reference path="./a.ts" />\nrun();\n',
            '/// <reference path="./b.ts" />\nrun();\n',
        ),
    ):
        assert _kind(path, a, b) == "", path


def test_a_rust_quote_char_literal_does_not_hide_an_open_string():
    old = "fn t() -> &'static str { let q = '\"'; let o = \"before\n// old\nafter\"; let r = '\"'; o }\n"
    assert _kind("a.rs", old, old.replace("old", "new")) == ""


def test_a_sphinx_testcode_docstring_edit_is_not_trivial(repo):
    cfg = _with_ci(Config.load(repo))
    old = 'def f():\n    """\n    .. testcode::\n\n        assert f() == 2\n    """\n    return 2\n'
    it = _worktree_change(repo, "src/mod.py", old, old.replace("== 2", "== 3"))
    assert not diff_is_trivial(it, cfg, repo, _paths(repo, it))


def test_every_reader_cut_at_the_budget_runs_the_whole_command_even_with_a_regression_test(
    repo, monkeypatch
):
    cfg = _with_ci(Config.load(repo))
    cfg.gates.unit_tests_max_files = 1
    run_cli(repo, "init")
    for n in ("a", "b"):
        _commit(
            repo,
            f"tests/test_{n}.py",
            'from pathlib import Path\n\n\ndef test_g():\n    Path("docs/guide.md").read_text()\n',
        )
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "docs/**")
    assert run_cli(repo, "claim", "T1", agent="a1")[0] == 0
    _add_commit(_tree(repo), "docs/guide.md", "words\n")
    monkeypatch.setattr(TSC, "_regression", lambda st, it: {"tests/test_reg.py"})
    monkeypatch.setattr(
        TSC, "tests_reading", lambda cfg, tree, paths: ({}, {"tests/test_a.py": "x"})
    )
    sc = _scope(repo, cfg)
    assert sc.scope == "full", (sc.scope, sc.why)


# -- the config knobs: [gates].inert_change_tier / inert_languages / inert_directives -----------


def _cfg_with(repo, **gates):
    cfg = _with_ci(Config.load(repo))
    for k, v in gates.items():
        setattr(cfg.gates, k, v)
    return cfg


def test_the_tier_knob_defaults_on_and_off_means_a_comment_edit_is_code(repo):
    cfg = _cfg_with(repo)
    assert cfg.gates.inert_change_tier == "on"
    it = _worktree_change(repo, "src/mod.py", "# a\nx = 1\n", "# b\nx = 1\n")
    paths = _paths(repo, it)
    assert diff_is_trivial(it, cfg, repo, paths)
    for tier in ("off", "nonsense"):
        assert not diff_is_trivial(it, _cfg_with(repo, inert_change_tier=tier), repo, paths), tier


def test_the_docs_tier_keeps_documents_inert_and_every_source_edit_code(repo):
    cfg = _cfg_with(repo, inert_change_tier="docs")
    it = _worktree_change(repo, "src/mod.py", "# a\nx = 1\n", "# b\nx = 1\n")
    assert not diff_is_trivial(it, cfg, repo, _paths(repo, it))
    _add_commit(_tree(repo), "docs/note.md", "words\n")
    docs = CO.changed_paths(repo, it)
    assert not diff_is_trivial(it, cfg, repo, docs)  # the source edit is still in the diff


def test_the_docs_tier_still_skips_a_documents_only_change(repo):
    cfg = _cfg_with(repo, inert_change_tier="docs")
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "docs/**")
    assert run_cli(repo, "claim", "T1", agent="a1")[0] == 0
    _add_commit(_tree(repo), "docs/guide.md", "words\n")
    pipe = _status(repo, cfg).pipeline
    assert "unit_tests" not in pipe and "ci" not in pipe, pipe


def test_a_project_language_joins_the_tier_and_can_withdraw_a_builtin(repo):
    old, new = "# note\nputs 1\n", "# other\nputs 1\n"
    assert _kind("a.rb", old, new) == ""  # no built-in descriptor: code
    st = CSX.settings(_cfg_with(repo, inert_languages=["ruby;.rb,.rake;#"]))
    syn = CSX.syntax_for("a.rb", st.syntaxes)
    assert syn is not None and CSX.text_kind(old, new, syn, st.directive) == "comment"
    gone = CSX.settings(_cfg_with(repo, inert_languages=["go;"]))
    assert CSX.syntax_for("a.go", gone.syntaxes) is None  # withdrawn: its files are code
    bad = CSX.settings(_cfg_with(repo, inert_languages=[";.x;#", "lang;.x", "ok;.y;--"]))
    assert CSX.syntax_for("a.x", bad.syntaxes) is None  # malformed entries are skipped
    assert CSX.syntax_for("a.y", bad.syntaxes) is not None


def test_a_project_directive_pattern_makes_that_comment_never_inert(repo):
    old, new = "// generated by foo 1\nfn a() {}\n", "// generated by foo 2\nfn a() {}\n"
    assert _kind("a.rs", old, new) == "comment"
    st = CSX.settings(_cfg_with(repo, inert_directives=["generated by"]))
    assert CSX.text_kind(old, new, CSX.syntax_for("a.rs"), st.directive) == ""


def test_a_jsx_pragma_and_a_csharp_interpolated_verbatim_string_are_never_judged():
    assert _kind("v.tsx", "// @jsx h\nrun();\n", "// @jsx other\nrun();\n") == ""
    old = 'var a = @$"a\\"; var b = @$"b\n// value is 1\n\\";\n'
    assert _kind("P.cs", old, old.replace("is 1", "is 2")) == ""


def test_the_inert_knobs_are_documented_in_the_config_guide():
    from pathlib import Path

    guide = (Path(__file__).resolve().parents[1] / "docs/guide/configuration.md").read_text()
    for key in ("inert_change_tier", "inert_languages", "inert_directives"):
        assert f"gates.{key}" in guide, key


def test_a_test_that_globs_a_computed_root_for_the_changed_extension_is_found(repo):
    from ddflow.services.docsonly import tests_reading

    cfg = Config.load(repo)
    _commit(
        repo,
        "tests/test_index.py",
        "import pathlib\n\nROOT = pathlib.Path(__file__).resolve().parents[1]\n\n\n"
        'def test_t():\n    for p in ROOT.glob("**/*.md"):\n        assert p.read_text()\n',
    )
    picked, _cut = tests_reading(cfg, repo, ["docs/guide/workflow.md"])
    assert "tests/test_index.py" in picked, picked


def test_an_event_log_only_change_runs_no_review_ci_or_test_through_the_pipeline(repo):
    cfg = _with_ci(Config.load(repo))
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "docs/**")
    assert run_cli(repo, "claim", "T1", agent="a1")[0] == 0
    _add_commit(_tree(repo), ".ddflow/events/z.jsonl", "{}\n")
    pipe = _status(repo, cfg).pipeline
    assert not {"unit_tests", "ci", "critic", "rubber_duck"} & set(pipe), pipe
    assert _scope(repo, cfg).scope == "covered"


def test_a_quote_inside_a_block_comment_does_not_hide_an_open_string():
    old = 'pub fn t() -> &\'static str {\n /* " */ let o = "begin\n// old\nend"; /* " */\n o\n}\n'
    assert _kind("a.rs", old, old.replace("old", "new")) == ""


def test_eslint_global_comments_and_sphinx_test_blocks_are_never_inert():
    assert _kind("a.js", "/* global foo */\nfoo();\n", "/* global bar */\nfoo();\n") == ""
    old = "/// .. testsetup::\n///     x = 1\nfn f() {}\n"
    assert _kind("a.rs", old, old.replace("1", "2")) == ""


def test_a_comment_fix_with_a_regression_test_and_no_reader_selects_the_regression_test(
    repo, monkeypatch
):
    cfg = _with_ci(Config.load(repo))
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "docs/**")
    assert run_cli(repo, "claim", "T1", agent="a1")[0] == 0
    _add_commit(_tree(repo), "docs/guide.md", "words\n")
    monkeypatch.setattr(TSC, "_regression", lambda st, it: {"tests/test_regression.py"})
    sc = _scope(repo, cfg)
    assert sc.scope == "selected", (sc.scope, sc.why)
    assert [t.path for t in sc.tests] == ["tests/test_regression.py"]


def test_code_after_a_block_comment_that_changes_is_not_trivial():
    old = "/* a\n b */\nint x = 1;\n"
    assert _kind("a.c", old, "/* a\n b */\nint x = 2;\n") == ""


def test_an_unusable_directive_or_language_setting_never_leaves_a_quiet_skip(repo):
    old, new = "// generated by foo 1\nfn a() {}\n", "// generated by foo 2\nfn a() {}\n"
    for bad in (["(?i)@custom"], ["(["], "generated by", [3]):
        st = CSX.settings(_cfg_with(repo, inert_directives=bad))
        assert st.tier == "off", bad  # never an active tier with a dropped guard
    ok = CSX.settings(_cfg_with(repo, inert_directives=["generated by"]))
    assert ok.tier == "on"
    assert CSX.text_kind(old, new, CSX.syntax_for("a.rs"), ok.directive) == ""
    scalar = CSX.settings(_cfg_with(repo, inert_languages="ruby;.rb;#"))
    assert CSX.syntax_for("a.rb", scalar.syntaxes) is None  # a scalar is not a language list


def test_more_tool_read_and_executed_comments_are_never_inert():
    assert _kind("a.js", "/* globals foo */\nfoo();\n", "/* globals bar */\nfoo();\n") == ""
    assert _kind("a.c", "// LCOV_EXCL_LINE\nint x;\n", "// GCOVR_EXCL_LINE\nint x;\n") == ""
    old = "/// Adds.\n///\n///    assert_eq!(add(1, 1), 2);\nfn add() {}\n"
    assert _kind("a.rs", old, old.replace("2)", "3)")) == ""  # a 4-space indented block
    tab = "/// Adds.\n///\n///\tassert_eq!(add(1, 1), 2);\nfn add() {}\n"
    assert _kind("a.rs", tab, tab.replace("2)", "3)")) == ""


def test_a_c_trigraph_splice_is_never_judged():
    old = "int x = 0;\n// old ??/\nx = 1;\n"
    assert _kind("a.c", old, old.replace("old", "new")) == ""


def test_a_project_language_with_single_quoted_multiline_strings_is_never_judged(repo):
    st = CSX.settings(_cfg_with(repo, inert_languages=["sql;.sql;--;/*|*/"]))
    syn = CSX.syntax_for("a.sql", st.syntaxes)
    old = "SELECT '\n-- old\n' AS body;\n"
    assert CSX.text_kind(old, old.replace("old", "new"), syn, st.directive) == ""


def test_a_sphinx_setup_docstring_edit_is_not_trivial_in_python(repo):
    cfg = _with_ci(Config.load(repo))
    old = 'def f():\n    """\n    .. testsetup::\n\n        x = 1\n    """\n    return 1\n'
    it = _worktree_change(repo, "src/mod.py", old, old.replace("x = 1", "x = 2"))
    assert not diff_is_trivial(it, cfg, repo, _paths(repo, it))
