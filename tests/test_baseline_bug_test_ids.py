"""A baseline-red bug records its failing test ids as a structured field (B1e7a0c907f).

The ids lived only in the prose summary: `gate_baseline._file` wrote them through
`baseline_summary.summary_text` and the roadmap review's obsolete pass read them back with
`ids_of_summary`, so a summary that does not parse (an id the parser splits wrongly, or a summary
edited later) degraded the bug to "cannot read a failing test id". `bug.found` now carries
`test_ids`, the fold keeps them on the bug, and the reader prefers them; the summary parser stays
the fallback for bugs filed before the field existed.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from test_roadmap_obsolete_caller_helpers import _project, _state

from ddflow.api import roadmap_obsolete as RO
from ddflow.api.knowledge.bugs import bug_found

ODD = "tests/test_odd.py::test_x[a, tests/test_b.py]"


def test_the_filer_passes_the_ids_as_a_field(monkeypatch):
    from ddflow.api import gate_baseline as GB

    recorded: dict = {}

    def fake_found(_repo, **kw):
        recorded.update(kw)
        return SimpleNamespace(exit=0, data={"id": kw["id"]}, reason="")

    monkeypatch.setattr(GB, "bug_found", fake_found)
    monkeypatch.setattr(GB, "_fix_globs", lambda _repo, ids: list(ids))
    GB._file(
        Path("/unused"), "a", "fix-X", "ci", [ODD], {"base": "release", "base_sha": "e2a6353240aa"}
    )
    assert recorded["test_ids"] == [ODD] and recorded["test_base"] == "release"


def test_the_field_is_folded_and_read_first_even_when_the_summary_does_not_parse(repo):
    _project(repo)
    out = bug_found(
        repo, id="B-red", agent="probe", severity="high", tags="baseline-red",
        globs=["tests/test_red.py"], summary="main is red: free prose nobody can parse",
        test_ids=[ODD, "tests/test_red.py::test_red"],
    )  # fmt: skip
    assert out.exit == 0, out.reason
    st = _state(repo)
    assert st.bugs["B-red"].test_ids == [ODD, "tests/test_red.py::test_red"]
    fix = st.bugs["B-red"].fix_task
    rows, notes = RO.candidates(st, {fix: {"terminal": False}})
    assert [r["regression_tests"] for r in rows] == [[ODD, "tests/test_red.py::test_red"]], notes


def test_an_old_bug_without_the_field_still_reads_its_summary(repo):
    from ddflow.services import baseline_summary as BS

    _project(repo)
    summary = BS.summary_text("main", "e2a6353240aa", ["tests/test_red.py::test_red"], "T", "ci")
    out = bug_found(
        repo, id="B-old", agent="probe", severity="high", tags="baseline-red",
        globs=["tests/test_red.py"], summary=summary,
    )  # fmt: skip
    assert out.exit == 0, out.reason
    st = _state(repo)
    assert st.bugs["B-old"].test_ids == []
    rows, _notes = RO.candidates(st, {st.bugs["B-old"].fix_task: {"terminal": False}})
    assert [r["regression_tests"] for r in rows] == [["tests/test_red.py::test_red"]]


def test_the_field_wins_over_a_summary_that_names_other_ids(repo):
    """The precedence itself: a summary that parses to the WRONG ids (edited, or split badly)
    does not override the recorded field."""
    from ddflow.services import baseline_summary as BS

    _project(repo)
    wrong = BS.summary_text("main", "e2a6353240aa", ["tests/test_wrong.py::test_w"], "T", "ci")
    out = bug_found(
        repo, id="B-red", agent="probe", severity="high", tags="baseline-red",
        globs=["tests/test_red.py"], summary=wrong, test_ids=[ODD],
    )  # fmt: skip
    assert out.exit == 0, out.reason
    st = _state(repo)
    rows, _notes = RO.candidates(st, {st.bugs["B-red"].fix_task: {"terminal": False}})
    assert [r["regression_tests"] for r in rows] == [[ODD]]


def test_the_filer_dedupes_on_the_recorded_ids(repo):
    """`_linked` (the filer's dedup) reads the field too: an id the open bug recorded is that
    bug's even when its summary does not name it, so no second bug is filed for it."""
    from ddflow.api import gate_baseline as GB

    _project(repo)
    out = bug_found(
        repo, id="B-red", agent="probe", severity="high", tags="baseline-red",
        globs=["tests/test_red.py"], summary="main is red (summary edited)", test_ids=[ODD],
    )  # fmt: skip
    assert out.exit == 0, out.reason
    assert GB._linked(repo, "probe", [ODD]) == "B-red"
    assert GB._linked(repo, "probe", ["tests/test_other.py::test_o"]) == ""


def test_the_recorded_base_wins_over_an_unparseable_summary(repo):
    _project(repo)
    out = bug_found(
        repo, id="B-rel", agent="probe", severity="high", tags="baseline-red",
        globs=["tests/test_red.py"], summary="red on the release line (edited prose)",
        test_ids=[ODD], test_base="release",
    )  # fmt: skip
    assert out.exit == 0, out.reason
    st = _state(repo)
    rows, _notes = RO.candidates(st, {st.bugs["B-rel"].fix_task: {"terminal": False}})
    assert [r["base"] for r in rows] == ["release"]
