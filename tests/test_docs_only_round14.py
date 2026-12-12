"""Findings of review round 14 (DX-docs-comment-only-skip-by-default): each failed before its
fix. Where the text rule or non-Python test discovery cannot be sound, the answer fails safe."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from test_docs_only_round13 import _cfg, _project_kind
from test_docs_only_skip_by_default import _kind
from test_trivial_tier import _commit

from ddflow.services import docsonly as DO

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _opted_in(monkeypatch):
    """The inert tier is opt-in; these tests are about the tier."""
    monkeypatch.setenv("DDFLOW_GATES_INERT_CHANGE_TIER", "on")


def _unchanged(path: str, text: str, old: str, new: str) -> str:
    assert old in text
    return _kind(path, text, text.replace(old, new))


@pytest.mark.parametrize("marker", ["FALLTHRU", "fall thru", "FALL-THRU", "falls_through"])
def test_every_fall_through_spelling_is_read_by_a_compiler(marker):
    src = f"case 1:\n    f();\n    /* {marker} */\ncase 2:\n"
    assert _unchanged("a.c", src, marker, "done") == ""


def test_a_project_entry_for_a_built_in_suffix_keeps_the_built_in_vetoes(repo):
    old = 'package m\n\n// static int f() { return 1; }\nimport "C"\n'
    new = old.replace("return 1", "return 2")
    assert _project_kind(repo, "go;.go;//", "x.go", old, new) == ""


def test_jsx_text_that_looks_like_a_comment_is_code():
    for src in ("const v = <div>\n// old\n</div>;\n", "const v = <>\n// old\n</>;\n"):
        for path in ("a.jsx", "a.tsx", "a.js"):
            assert _unchanged(path, src, "old", "new") == "", (path, src)


def test_a_block_directive_covers_its_continuation_lines():
    src = '/* eslint-disable\nno-console */\nconsole.log("x");\n'
    assert _unchanged("a.js", src, "no-console", "no-alert") == ""
    plain = "/* about\nthe old way */\nconst x = 1;\n"
    assert _unchanged("a.js", plain, "old", "new") == "comment"


def test_a_flow_suppression_is_read_by_a_tool():
    for marker in ("$FlowFixMe", "$FlowIgnore", "$FlowExpectError"):
        src = f"/* @flow */\n// {marker}\nconst n = 1;\n"
        assert _unchanged("a.js", src, marker, "done") == "", marker


@pytest.mark.parametrize(
    "magic",
    ["frozen_string_literal: true", "shareable_constant_value: literal", "warn_indent: true",
     "-*- frozen_string_literal: true -*-", "typed: strict"],
)  # fmt: skip
def test_a_ruby_magic_comment_is_read_by_the_interpreter(repo, magic):
    old = f"# {magic}\ns = 1\n"
    assert _project_kind(repo, "ruby;.rb;#", "a.rb", old, "# done\ns = 1\n") == ""


@pytest.mark.parametrize("lead", ["%W[", "%I[", "%r{", "%x(", "%s(", "%|", "%<"])
def test_every_ruby_percent_literal_is_never_judged(repo, lead):
    old = f"lines = {lead}\n# old\n]\n"
    assert _project_kind(repo, "ruby;.rb;#", "b.rb", old, old.replace("old", "new")) == ""


def test_a_rust_read_dir_of_the_root_is_a_walk():
    assert DO._walks('for e in std::fs::read_dir(".").unwrap() {}', "docs/guide.md")


@pytest.mark.parametrize(
    "path,body",
    [
        ("tests/walk.rs", '#[test]\nfn t() { std::fs::read_dir(Path::new(".")); }\n'),
        ("tests/docs_test.cpp", "std::filesystem::directory_iterator(current_path());\n"),
        ("src/lib.rs", '#[cfg(test)]\nmod t { const G: &str = include_str!("../x"); }\n'),
        ("src/lib.rs", "#[tokio::test]\nasync fn t() { load() }\n"),
        ("src/readme.go", "//go:embed docs/*\nvar docs embed.FS\n"),
        ("src/a.js", 'import text from "./guide.md";\n'),
        ("App.Tests/DocFacts.cs", "[Fact]\npublic void T() { Load(); }\n"),
        ("tests/check_docs.rb", 'File.read(File.join(root, name))\n'),
        ("tests/check_readme.pl", "open my $fh, '<', $name;\n"),
        ("tests/run", "#!/bin/sh\ngrep -q Title \"$1\"\n"),
    ],
)  # fmt: skip
def test_a_test_outside_python_may_read_any_changed_document(repo, path, body):
    _commit(repo, "docs/guide.md", "# Title\n")
    _commit(repo, path, body)
    cfg = _cfg(repo)
    picked, cut = DO.tests_reading(cfg, repo, ["docs/guide.md"])
    assert path in picked, picked
    assert DO._needs_ci(cfg, repo, picked, cut)


def test_a_source_without_tests_and_a_withdrawn_path_are_no_readers(repo):
    _commit(repo, "docs/guide.md", "# Title\n")
    _commit(repo, "src/lib.rs", "pub fn f() {}\n")
    _commit(repo, "tests/fixtures/sample.js", "const x = 1;\n")
    _commit(repo, "tests/fixtures/LICENSE", "MIT\n")
    cfg = _cfg(repo, inert_test_paths=["!tests/fixtures/**/*.js"])
    assert DO.tests_reading(cfg, repo, ["docs/guide.md"]) == ({}, {})


def test_a_code_comment_edit_does_not_take_every_non_python_test(repo):
    _commit(repo, "src/lib.rs", "// old\npub fn f() {}\n")
    _commit(repo, "tests/it.rs", "#[test]\nfn t() {}\n")
    assert DO.tests_reading(_cfg(repo), repo, ["src/lib.rs"]) == ({}, {})


def test_the_guide_names_both_knobs_that_make_prose_beside_code_inert():
    text = (ROOT / "docs/guide/workflow.md").read_text()
    bullet = text.split("* **Comment-only and docstring-only code", 1)[1].split("\n* ", 1)[0]
    assert "[gates].doc_globs" in bullet and "[enforce].doc_globs" in bullet


def test_the_upgrade_note_says_when_ci_still_runs():
    path = ROOT / "ddflow/templates/upgrade/unreleased/knob_added.gates.inert_change_tier.toml"
    assert "ci still runs" in tomllib.loads(path.read_text())["change"][0]["effect"]
