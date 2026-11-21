"""DG-regtest-nodeid-help: `--regression-test` says it takes a pytest node id, and a bug filed
with `--test` names that id as the candidate regression test in its closing hint."""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

NODE_ID_FORM = "pytest node id"


def test_complete_and_bug_fixed_help_name_the_node_id_form(repo):
    for argv in (("complete", "--help"), ("bug", "fixed", "--help")):
        code, out, err = run_cli(repo, *argv)
        text = " ".join((out + err).split())
        assert code == 0
        assert NODE_ID_FORM in text, (argv, text)
        assert "path/to/test_x.py::test_name" in text, (argv, text)


def test_bug_found_with_a_test_names_it_as_the_candidate(repo):
    run_cli(repo, "init")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_a.py").write_text("def test_a():\n    assert False\n", encoding="utf-8")
    code, out, err = run_cli(
        repo, "bug", "found", "--summary", "demo", "--test", "tests/test_a.py::test_a"
    )
    assert code == 0, (out, err)
    text = out + err
    assert "--regression-test tests/test_a.py::test_a" in text, text
    assert "--regression-test <test>" not in text, text
    bug = re.search(r"\bB[0-9a-f]{10}\b", text).group(0)
    code, shown, err = run_cli(repo, "show", bug)
    assert code == 0, (shown, err)
    assert "test tests/test_a.py::test_a: exit" in shown, shown
    assert "the candidate for `--regression-test`" in shown, shown


def test_bug_found_without_a_test_keeps_the_placeholder_with_the_form(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "bug", "found", "--summary", "demo two")
    assert code == 0, (out, err)
    assert "--regression-test <path/to/test_x.py::test_name>" in out + err


def test_a_bare_file_given_to_test_is_shown_as_the_form_to_complete(repo):
    run_cli(repo, "init")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_b.py").write_text("def test_b():\n    assert False\n", encoding="utf-8")
    code, out, err = run_cli(
        repo, "bug", "found", "--summary", "demo three", "--test", "tests/test_b.py"
    )
    assert code == 0, (out, err)
    assert "--regression-test <tests/test_b.py::test_name>" in out + err
