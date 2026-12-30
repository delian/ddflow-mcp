"""Bbed84d670b: a finding that calls the reviewed Python file broken, though that file compiles.

A server lost parts of the text it was sent and its model reported the damage as syntax errors (135 of
727 reviews; the diff ddflow sent was whole, R-lan-kimi-lost-text). Such a finding is disproved by
compiling the file, and by the line it quotes with a piece missing: it stays on the record, does not
count, and the part of the diff the reviewer misread is reviewed by another one. Without a missing
piece the finding counts as before, and says that the file compiles."""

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
WHOLE = "seen = setup(repo, folder)  #"
CLAIM = "`seen folder)  # p` is invalid Python syntax, so collecting this module raises a `SyntaxError`."
MISREAD = f"cat <<'EOF'\nFINDING HIGH a.py:1\n{CLAIM}\n\nSTATUS: FINDINGS 1\nEOF\n"

# --- four real findings, whole, with the lines of the diff that was sent ----------------------------

REAL = {
    "closing report": (
        "tests/test_closing_report.py",
        '+    _refusals.note(repo, call, {"result": _reply._outcome_result(told, "text", as_text=True)})\n'
        "+    assert _rows(repo) == []\n",
        'The added doctor regression test is invalid Python: `_reply._out "text", as_text=True` juxtaposes '
        "an attribute expression and a string literal without a call or operator. Collecting this module "
        "with pytest, or compiling it directly, raises `SyntaxError`, so none of the closing-report tests "
        "in the module can run.",
    ),
    "order names": (
        "tests/test_review_order_names.py",
        "+):\n+    seen = _setup(repo, tmp_path)\n+    _order(monkeypatch, name)\n",
        "`seen tmp_path)` is invalid Python syntax, so collecting this test module raises a `SyntaxError`. "
        "Consequently, none of the new failover tests execute and a normal pytest run fails during "
        "collection. This presumably needs to be `seen = _setup(repo, tmp_path)`.",
    ),
    "resources": (
        "tests/test_resources_pressure.py",
        "+    monkeypatch.chdir(tmp_path)  # not the real project, where a command keeps its log\n"
        "     ran = []\n",
        "The added line `monkeypatch.chdir not the real project, where a command keeps its log` is invalid "
        "Python: it omits both `(tmp_path)` and the `#` starting the intended comment. Any test run that "
        "collects this module raises a `SyntaxError` at this line, preventing all tests in the file from "
        "running.",
    ),
    "lease snapshot": (
        "ddflow/services/leases/snapshot.py",
        '+    return kind == "lease.renewed" and subject not in leases\n+\n+\n def from_log(log):\n',
        'The added `_unknown` function is syntactically invalid: `return kind == "lease.renewed" and+` '
        "leaves `and` without a right-hand operand and `+` without an expression. Importing "
        "`ddflow.services.leases.snapshot`—as the new test module does—therefore raises "
        "`SyntaxError` before any snapshot projection, hook, or test can run.",
    ),
}


def _file(sent: str) -> bytes:
    """A file that compiles and holds the added lines of ``sent`` as code."""
    lines = [line[1:].strip() for line in sent.splitlines() if line.startswith("+")]
    body = "\n".join(f"    {line}" for line in lines if line and line != "):")
    return f"def f():\n{body}\n".encode()


def _tested(path: str, sent: str, text: str, *source: bytes | None) -> tuple[bool, Finding]:
    finding = Finding("HIGH", path, text, f"{path}:7")
    held = source[0] if source else _file(sent)
    return RV.parse_claim.tested(finding, sent, lambda _path: held), finding


@pytest.mark.parametrize(("path", "sent", "text"), REAL.values(), ids=REAL)
def test_a_line_quoted_with_a_piece_missing_was_misread(path, sent, text):
    misread, finding = _tested(path, sent, text)
    assert misread and finding.malformed.startswith("disproved")
    assert path in finding.malformed and finding.detail == text


@pytest.mark.parametrize(("path", "sent", "text"), REAL.values(), ids=REAL)
@pytest.mark.parametrize(
    "source", [b"seen b)\n", b"\x00", None], ids=["broken", "no text", "unreadable"]
)
def test_only_a_file_that_compiles_disproves_it(path, sent, text, source):
    assert _tested(path, sent, text, source) == (False, Finding("HIGH", path, text, f"{path}:7"))


def test_the_file_is_compiled_and_never_run():
    path, sent, text = REAL["resources"]
    assert _tested(
        path, sent, text, b"raise SystemExit('the reviewed file was run')\n" + _file(sent)
    )[0]


# --- what still counts: with the note, and never set aside -------------------------------------------

#: The Python that compiled it: the finding may be right for another one.
HERE = f"Python {sys.version_info.major}.{sys.version_info.minor}"
SENT = (
    "+    total = count(first, second)\n+    return total  # one line\n"
    "+    total_items(staged(path)).items()\n"
)
COUNTS = {
    "a function is only named": "On latin-1 text the reader raises `SyntaxError` and `total_items()` is empty.",
    "the quote is no part of the claim": "`total = count(second)` is slow. This file is invalid Python.",
    "too much is missing": "`total  # one line` is invalid Python.",
    "one end says nothing": "`total = count(first, secon)` is invalid Python.",
    "the line is quoted whole": "`total = count(first, second)` is invalid Python syntax on Python 2.",
    "two lines are quoted whole": "```\ntotal = count(first, second)\nreturn total\n``` is invalid Python.",
    "nothing is quoted": "This file has invalid syntax: it uses structural pattern matching.",
    "another text is quoted": "The stub `helper.pyi` holds `def broken(first`, which is invalid syntax.",
    "the quote is too short": "`tot = cond)` is invalid Python.",
    "the ends are not of one line": "`total = count(another)` is invalid Python.",
}


@pytest.mark.parametrize("text", COUNTS.values(), ids=COUNTS)
def test_without_a_missing_piece_the_finding_counts_and_says_that_the_file_compiles(text):
    misread, finding = _tested("a.py", SENT, text)
    assert not misread and not finding.malformed
    assert finding.detail == f"(ddflow: a.py compiles as it was reviewed, on {HERE}.) {text}"


OTHER_PYTHON = [
    "`total = count(second)` is invalid Python syntax on Python 3.11.",
    "`total = count(second)` is invalid syntax for Python 2.",
    "Under 3.11 the line `total = count(second)` raises `SyntaxError`.",
    "`total = count(second)` raises `SyntaxError` with `python3.12`.",
    "`total = count(second)` is invalid syntax on py311.",
    "`total = count(second)` is not valid Python before PEP 695.",
    "`total = count(second)` is invalid syntax on the older interpreters the project supports.",
    "This is invalid syntax: `total = count(second)`. The oldest supported version cannot parse it.",
    "`total = count(second)` is invalid Python. `requires-python` still allows what cannot read it.",
]


@pytest.mark.parametrize("text", OTHER_PYTHON)
def test_a_finding_that_speaks_of_a_version_of_python_always_counts(text):
    """Local runs are on the newest Python while older ones are supported (Q6a6d8b5778): "breaks on an
    older one" is a finding nobody else brings, and that the file compiles here says nothing of it."""
    misread, finding = _tested("a.py", SENT, text)
    assert not misread and finding.detail.endswith(text) and HERE in finding.detail


@pytest.mark.parametrize(
    "text",
    [
        "Invalid Python syntax: `total = count(second)`.",
        "Raises `SyntaxError` when imported: `total = count(second)`.",
        "Syntactically invalid: `total = count(second)`, so `python3 -m py_compile a.py` fails.",
    ],
)
def test_a_claim_may_begin_its_sentence(text):
    misread, finding = _tested("a.py", SENT, text)
    assert misread and finding.malformed.startswith("disproved")


LINE = "total = count(first, second)"
ELSEWHERE = {
    "a string of the file": f"HOOK = '{LINE}'\n",
    "a longer string": f'HOOK = """def hook():\n    {LINE}\n    return total\n"""\n',
    "an f-string": f"HOOK = f'{LINE} # {{name}}'\n",
    "a comment": f"# {LINE}\n",
    "a comment after code": f"x = 1  # {LINE}\n",
    "a like line without its plus": f"{LINE.replace(' = ', ' = +')}\n",
    "another file": "x = 1\n",
}
WORDS = [
    "The generated hook holds {}, which is invalid Python.",
    "The hook produces {}, which is invalid Python.",
    "This function wrote invalid Python: {}.",
    "The hook on disk is then {}, syntactically invalid.",
]


@pytest.mark.parametrize("words", WORDS)
@pytest.mark.parametrize("held", ELSEWHERE.values(), ids=ELSEWHERE)
def test_a_line_that_is_no_code_of_the_file_is_no_evidence_whatever_the_words(held, words):
    text = words.format("`total = count(second)`")
    sent = "".join(f"+{line}\n" for line in (held + LINE).splitlines())
    misread, finding = _tested("a.py", sent, text, (held + "name = 1\n").encode())
    assert not misread and finding.detail.endswith(text)


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("a.py", "`total = count(second)` runs outside the `except (OSError, SyntaxError)`."),
        ("a.py", "The loop over `total = count(second)` never ends."),
        ("a.js", "`total = count(second)` is invalid syntax."),
        ("", "`total = count(second)` is invalid syntax."),
    ],
    ids=["a caught error", "no claim", "no python", "no place"],
)
def test_any_other_finding_is_left_as_it_is(path, text):
    assert _tested(path, SENT, text) == (False, Finding("HIGH", path, text, f"{path}:7"))


# --- a whole review --------------------------------------------------------------------------------


def _first(tmp_path: Path, body: str) -> None:
    cli = tmp_path / "fake-reviewer"
    # it answers so for the part of the diff that holds the line, and finds nothing in any other
    cli.write_text(f'#!/bin/sh\ncase "$(cat)" in *"folder)  #"*) {body};; *) {CLEAN};; esac\n')
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def item(repo, tmp_path):
    _setup(repo, tmp_path)
    return repo


def test_another_reviewer_reads_what_the_first_one_misread(item, tmp_path):
    _first(tmp_path, MISREAD)
    _second(item, tmp_path, CLEAN)
    _chain(item)
    _commit(item, {"a.py": WHOLE})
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
    _commit(item, {"a.py": WHOLE})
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
    _commit(item, {"a.py": WHOLE})
    assert _review(item).data["outcome"] == "failed"


def test_another_finding_beside_the_claim_still_counts(item, tmp_path):
    both = MISREAD.replace(
        "STATUS: FINDINGS 1", "FINDING HIGH a.py:1\nx is never used\n\nSTATUS: FINDINGS 2"
    )
    _first(tmp_path, both)
    _second(item, tmp_path, CLEAN)
    _chain(item)
    _commit(item, {"a.py": WHOLE})
    assert _review(item).data["outcome"] == "failed"


def test_a_file_that_really_is_broken_fails_the_gate(item, tmp_path):
    _first(tmp_path, MISREAD)
    _second(item, tmp_path, CLEAN)
    _chain(item)
    _commit(item, {"a.py": "seen folder)  #"})
    out = _review(item)
    assert out.data["outcome"] == "failed"
    assert not _gate(item).evidence["chunk_findings"][0]["malformed"]
