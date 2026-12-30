"""Bbed84d670b: a finding that calls the reviewed Python file broken, though that file compiles.

A server lost parts of the text it was sent and its model reported the damage as syntax errors (135 of
727 reviews; the diff ddflow sent was whole, R-lan-kimi-lost-text). Such a finding is disproved by
compiling the file: it stays on the record, does not count, and the part of the diff the reviewer
misread is reviewed by another one. Only a claim about the file itself is tested that way."""

from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_review_partial_delta_chunk import _commit, _gate, _review, _setup
from test_review_rounds_unreviewed import _chain, _second

from ddflow.services import review as RV
from ddflow.services.review.model import Finding

CLEAN = "echo 'STATUS: NO FINDINGS'\n"
CLAIM = (
    "The line `seen b)` is invalid Python syntax, so collecting this module raises a `SyntaxError`."
)
MISREAD = f"cat <<'EOF'\nFINDING HIGH a.py:1\n{CLAIM}\n\nSTATUS: FINDINGS 1\nEOF\n"

# --- which findings are such a claim: texts of real reviews, shortened -----------------------------

ITSELF = [
    ("tests/test_order.py", "`seen tmp_path)` is invalid Python syntax, so collecting this test module raises a "
     "`SyntaxError`. Consequently, none of the new tests execute."),
    ("tests/test_x.py", "The added line `monkeypatch.chdir not the real project` is invalid Python: it omits "
     "both `(tmp_path)` and the `#`."),
    ("ddflow/services/leases/snapshot.py", "The added `_unknown` function is syntactically invalid: `return kind "
     '== "lease.renewed" and+` leaves `and` without a right-hand operand.'),
    ("tests/test_p.py", "The file ends with `def broken(_frame):`, with no indented body. Consequently, "
     "`python -m py_compile tests/test_p.py` raises `IndentationError: expected an indented block`."),
    ("ddflow/adapters/fs.py", "`except O return None` is invalid Python syntax, so importing "
     "`ddflow.adapters.fs` raises `SyntaxError`."),
]  # fmt: skip
OTHERWISE = [
    ("pkg/foo.py", "foo.py has invalid syntax on Python 2."),
    ("pkg/foo.py", "The stub `foo.pyi` has invalid syntax."),
    ("pkg/foo.py", "HELPER.PY has invalid syntax."),
    ("pkg/foo.py", "This file has invalid syntax: the f-string reuses its outer quote character."),
    ("pkg/foo.py", "The module is not valid Python: `type Pair[T] = tuple[T, T]` is a type alias statement."),
    ("pkg/model.py", "Importing `pkg.models` raises `SyntaxError`."),
    ("pkg/foo.py", "foo.py imports helper.py, which has invalid syntax."),
    ("pkg/model.py", "Unlike `model.py`, `models.py` is syntactically invalid."),
    ("pkg/foo.py", "foo.py is where a SyntaxError is caught and handled."),
    ("pkg/foo.py", "This file has invalid syntax under Python 3.11 because it uses PEP 695 generics."),
    ("pkg/foo.py", "The module uses PEP 701 f-strings, which is invalid Python syntax on older interpreters."),
    ("pkg/foo.py", "The docstring example in this file has invalid syntax: it omits a closing bracket."),
    ("ddflow/hooks.py", "The generated module is invalid Python, so importing it raises `SyntaxError`."),
    ("ddflow/hooks.py", "The name is not quoted. The file this writes is syntactically invalid."),
    ("ddflow/hooks.py", "A quote in the user's title ends the literal, and the new file is not valid Python."),
    ("scripts/lifecycle_data.py", "If the scenario writes `FORMAT_PY` to `format.py` and then imports it, the "
     "generated module raises `SyntaxError: unterminated string literal`."),
    ("tests/test_gate.py", "The pattern becomes an actual newline inside the generated `strip.py`, making the hook "
     "script syntactically invalid."),
    ("ddflow/api/launch.py", "Given a project config that names `ddflow/__init__.py`, the guard passes and "
     "overwrites the tracked file with the marker sentence (invalid Python)."),
    ("ddflow/services/archdeps.py", "`_roots` promises None when a file cannot be parsed, but it only catches "
     "`OSError` and `SyntaxError`."),
    ("ddflow/services/durations.py", "`fold` catches only `OSError`, `ValueError`, `SyntaxError`, so the "
     "`TypeError` propagates and can abort the run."),
    ("ddflow/services/collect.py", "ImportError/SyntaxError raised while importing the module or its "
     "`conftest.py` is counted as a failed test."),
    ("tests/test_range.py", "The guard reports no problem while the sibling layer is a syntactically broken "
     "TOML file."),
    ("ddflow/x.py", "If the caller passes an empty list the module raises `SyntaxError`."),
    ("ddflow/x.py", "Importing the plugin named in `other.py` raises `SyntaxError` there."),
    ("ddflow/x.py", "The loop never ends."),
]  # fmt: skip


@pytest.mark.parametrize(("path", "text"), ITSELF)
def test_a_claim_that_the_file_itself_does_not_parse(path, text):
    assert RV.parse_claim.claimed(Finding("HIGH", path, text, f"{path}:7")) == path


@pytest.mark.parametrize(("path", "text"), OTHERWISE)
def test_a_finding_about_anything_else_is_left_alone(path, text):
    assert RV.parse_claim.claimed(Finding("HIGH", path, text, f"{path}:7")) == ""


def test_only_a_python_file_is_tested():
    assert RV.parse_claim.claimed(Finding("HIGH", "a.js", CLAIM, "a.js:1")) == ""
    assert RV.parse_claim.claimed(Finding("HIGH", "", CLAIM, "")) == ""


# --- what disproves it -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "disproved"),
    [(b"x = 1\n", True), (b"seen b)\n", False), (b"\x00", False), (None, False)],
    ids=["compiles", "is broken", "no source text", "cannot be read"],
)
def test_only_a_file_that_compiles_disproves_the_claim(source, disproved):
    why = RV.parse_claim.disproof(Finding("HIGH", "a.py", CLAIM, "a.py:1"), lambda path: source)
    assert bool(why) is disproved
    assert not why or (why.startswith("disproved") and "a.py" in why)


def test_the_file_is_compiled_and_never_run():
    ran = b"raise SystemExit('the reviewed file was run')\n"
    assert RV.parse_claim.disproof(Finding("HIGH", "a.py", CLAIM, "a.py:1"), lambda path: ran)


# --- a whole review --------------------------------------------------------------------------------


def _first(tmp_path: Path, body: str) -> None:
    cli = tmp_path / "fake-reviewer"
    cli.write_text("#!/bin/sh\nin=$(cat)\n" + body)
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def item(repo, tmp_path):
    _setup(repo, tmp_path)
    return repo


def test_another_reviewer_reads_what_the_first_one_misread(item, tmp_path):
    _first(tmp_path, MISREAD)
    _second(item, tmp_path, CLEAN)
    _chain(item)
    _commit(item, {"a.py": "x = 1  #"})
    out = _review(item)
    assert out.data["outcome"] == "passed", out.reason
    ev = _gate(item).evidence
    kept = ev["chunk_findings"]
    assert kept and all(f["malformed"].startswith("disproved") for f in kept)
    assert {f["reviewer"] for f in kept} == {"fake"}
    [again] = ev["chunk_retry"]
    assert again["reviewer"] == "second"
    assert again["recovered"] == [u["chunk"] for u in again["first_try"]]
    assert "disproved" in out.data["text"]


def test_with_nobody_else_to_ask_the_part_stays_unreviewed(item, tmp_path):
    _first(tmp_path, MISREAD)
    _chain(item)
    _commit(item, {"a.py": "x = 1  #"})
    out = _review(item)
    assert out.data["outcome"] == "partial", "a misread text is no clean review"
    ev = _gate(item).evidence
    assert "misread" in ev["unreviewed"][0]["reason"]
    assert ev["chunk_findings"][0]["malformed"].startswith("disproved")


def test_what_the_second_reviewer_finds_counts(item, tmp_path):
    _first(tmp_path, MISREAD)
    _second(
        item,
        tmp_path,
        "printf 'FINDING HIGH a.py:1\\nx is never used\\n\\nSTATUS: FINDINGS 1\\n'\n",
    )
    _chain(item)
    _commit(item, {"a.py": "x = 1  #"})
    assert _review(item).data["outcome"] == "failed"


def test_another_finding_beside_the_claim_still_counts(item, tmp_path):
    both = MISREAD.replace(
        "STATUS: FINDINGS 1", "FINDING HIGH a.py:1\nx is never used\n\nSTATUS: FINDINGS 2"
    )
    _first(tmp_path, both)
    _second(item, tmp_path, CLEAN)
    _chain(item)
    _commit(item, {"a.py": "x = 1  #"})
    assert _review(item).data["outcome"] == "failed"


def test_a_file_that_really_is_broken_fails_the_gate(item, tmp_path):
    _first(tmp_path, MISREAD)
    _second(item, tmp_path, CLEAN)
    _chain(item)
    _commit(item, {"a.py": "seen b)  #"})
    out = _review(item)
    assert out.data["outcome"] == "failed"
    assert not _gate(item).evidence["chunk_findings"][0]["malformed"]
