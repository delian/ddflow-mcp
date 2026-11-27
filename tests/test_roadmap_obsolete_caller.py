"""Summary contracts and scheduled-review calls for obsolete baseline-red bugs.

The filed test ids round-trip through the machine-readable summary. The scheduled pass rechecks
them, files evidence-backed PROPOSALs on fix tasks, bounds and resumes work by fix-task group, and
never closes or abandons a bug automatically. Real runner verdicts have their own module.
"""

from __future__ import annotations

from pathlib import Path

from conftest import run_cli
from test_roadmap_obsolete_caller_helpers import (
    GREEN_ID,
    RED_ID,
    _file_red_bug,
    _project,
    _state,
)

from ddflow.services import baseline_summary as BS

# -- the filed summary is a machine-readable contract ---------------------------------------


def test_the_baseline_red_summary_gives_back_the_test_ids_it_was_filed_with():
    ids = [GREEN_ID, "tests/golden/test_golden_outputs.py::test_output[config --explain]"]
    text = BS.summary_text("main", "e2a6353240aa", ids, "fix-X", "unit_tests")

    assert text == (
        "main (e2a63532) is red: " + ", ".join(ids) + " fail on it as well as in fix-X's "
        "unit_tests gate (baseline-red)"
    )
    assert BS.ids_of_summary(text) == ids


def test_parametrised_and_file_ids_survive_the_round_trip_whole():
    ids = ["tests/test_p.py::test_x[a, b::c]", "tests/test_mod.py", "tests/test_q.py::test_y"]
    text = BS.summary_text("main", "e2a6353240aa", ids, "fix-X", "ci")

    assert BS.ids_of_summary(text) == ids


def test_an_unbalanced_bracket_in_a_parameter_does_not_swallow_the_next_id():
    ids = ["tests/test_re.py::test_match[[a-z]", "tests/test_q.py::test_red"]
    text = BS.summary_text("main", "e2a6353240aa", ids, "fix-X", "ci")

    assert BS.ids_of_summary(text) == ids


def test_a_summary_not_written_by_the_filer_names_no_ids():
    assert BS.ids_of_summary("B175 phase-release config is missing from snapshots") == []
    assert BS.ids_of_summary("") == []


def test_the_filer_writes_its_summary_through_the_shared_contract(monkeypatch):
    from types import SimpleNamespace

    from ddflow.api import gate_baseline as GB

    recorded: dict = {}

    def fake_found(_repo, **kw):
        recorded.update(kw)
        return SimpleNamespace(exit=0, data={"id": kw["id"]}, reason="")

    monkeypatch.setattr(GB, "bug_found", fake_found)
    monkeypatch.setattr(GB, "_fix_globs", lambda _repo, ids: list(ids))
    found = {"base": "main", "base_sha": "e2a6353240aa"}
    GB._file(Path("/unused"), "a", "fix-X", "ci", [GREEN_ID], found)

    assert recorded["tags"] == "baseline-red"
    assert BS.ids_of_summary(recorded["summary"]) == [GREEN_ID]


def test_a_balanced_parameter_holding_test_paths_stays_one_id():
    ids = [
        "tests/test_sweep.py::test_run[tests/test_a.py::test_x, tests/test_b.py::test_y]",
        "tests/test_other.py::test_z",
    ]
    text = BS.summary_text("main", "e2a6353240aa", ids, "fix-X", "ci")

    assert BS.ids_of_summary(text) == ids


def test_top_level_commas_and_stray_brackets_inside_one_id_keep_it_whole():
    ids = [
        "tests/test_x.py::TestX::test_y (i=1, j=2)",
        "tests/test_a.py::test_x[a], [b]",
        "tests/test_q.py::test_red",
    ]
    text = BS.summary_text("main", "e2a6353240aa", ids, "fix-X", "ci")

    assert BS.ids_of_summary(text) == ids


def test_the_summary_gives_back_the_base_it_was_filed_against():
    text = BS.summary_text("release", "e2a6353240aa", [GREEN_ID], "fix-X", "ci")

    assert BS.base_of_summary(text) == "release"
    assert BS.base_of_summary("free prose") == ""


# -- the production caller: the scheduled roadmap review pass -------------------------------


def test_the_roadmap_review_run_files_a_passing_red_as_a_proposal_and_closes_nothing(repo):
    from ddflow.api import roadmap as R

    sha = _project(repo)
    fix_green = _file_red_bug(repo, [GREEN_ID], "B-green")
    fix_red = _file_red_bug(repo, [RED_ID], "B-red")

    out = R.review(repo, {"action": "run"})

    assert out.exit == 0, out.reason
    st = _state(repo)
    proposals = [
        rec
        for rec in st.defs.values()
        if rec.kind == "proposal" and "obsolete_baseline_red" in (rec.fields.get("tags") or [])
    ]
    assert [p.fields["target"] for p in proposals] == [fix_green]
    body = proposals[0].fields["body"]
    assert "B-green" in body and sha[:8] in body and GREEN_ID in body
    assert "Change:" not in body, "closing a bug is never a mechanical change"
    # nothing was closed or abandoned: the bug and both fix tasks stay open
    assert not st.bugs["B-green"].fixed_at and not st.bugs["B-green"].invalid_at
    assert st.items[fix_green].state == "open" and st.items[fix_red].state == "open"


def test_a_baseline_red_bug_whose_ids_cannot_be_read_is_noted_not_skipped_silently(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.api.knowledge.bugs import bug_found
    from ddflow.config import Config
    from ddflow.services.roadmap_review import snapshot as S

    _project(repo)
    out = bug_found(
        repo, id="B-prose", agent="probe", tags="baseline-red", summary="main is red somewhere"
    )
    assert out.exit == 0, out.reason
    st = _state(repo)

    report = RO.findings(repo, Config.load(repo), st, S.snapshot(st))

    assert report.findings == []
    assert any("B-prose" in n and "test id" in n for n in report.notes)


def test_the_pass_rechecks_at_most_max_proposals_bugs_and_names_the_rest(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config
    from ddflow.services.roadmap_review import snapshot as S

    _project(repo)
    for n in range(3):
        _file_red_bug(repo, [GREEN_ID], f"B-cap{n}")
    run_cli(repo, "config", "--set", "roadmap.max_proposals", "2")
    st = _state(repo)
    asked: list[str] = []

    def fake_runner(_repo, _cfg, wanted, **_kw):
        import contextlib

        from ddflow.services.roadmap_review import obsolete as OBS

        asked.extend(sorted(wanted))
        return contextlib.nullcontext(lambda _b, _t: OBS.Recheck("failed", commit="x"))

    report = RO.findings(repo, Config.load(repo), st, S.snapshot(st), make_runner=fake_runner)

    assert asked == ["B-cap0", "B-cap1"]
    assert any("1 more" in n and "B-cap2" in n for n in report.notes)


# -- one proposal per fix task; open and decided proposals are not rerun ---------------------


def test_bugs_sharing_one_fix_task_become_one_proposal_naming_both():
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.services.roadmap_review import obsolete as OBS

    rows = [
        {
            "id": b,
            "state": "open",
            "tags": ["baseline-red"],
            "regression_tests": [GREEN_ID],
            "target": "fix-shared",
        }
        for b in ("B-one", "B-two")
    ]
    report = OBS.baseline_red(rows, lambda *_a: OBS.Recheck("passed", commit="base-sha"))

    (merged,) = RO._merge_shared(report.findings)

    assert merged.ids == ("fix-shared",)
    assert "B-one" in merged.detail and "B-two" in merged.detail
    assert merged.op is None


def test_a_bug_with_an_open_proposal_is_not_rechecked_and_the_cap_moves_on(repo):
    from ddflow.api import roadmap_apply as RA
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config
    from ddflow.services.roadmap_review import classes as C
    from ddflow.services.roadmap_review import snapshot as S

    _project(repo)
    first = _file_red_bug(repo, [GREEN_ID], "B-cap0")
    _file_red_bug(repo, [GREEN_ID], "B-cap1")
    run_cli(repo, "config", "--set", "roadmap.max_proposals", "1")
    key = C.key_of("obsolete_baseline_red", [first], None)
    RA._file_proposals(
        repo,
        [
            {
                "key": key,
                "kind": "obsolete_baseline_red",
                "ids": [first],
                "detail": "d",
                "evidence": "e",
                "op": None,
            }
        ],
        "probe",
    )
    st = _state(repo)
    asked: list[str] = []

    def fake_runner(_repo, _cfg, wanted, **_kw):
        import contextlib

        from ddflow.services.roadmap_review import obsolete as OBS

        asked.extend(sorted(wanted))
        return contextlib.nullcontext(lambda _b, _t: OBS.Recheck("failed", commit="x"))

    report = RO.findings(repo, Config.load(repo), st, S.snapshot(st), make_runner=fake_runner)

    assert asked == ["B-cap1"]
    assert not any("B-cap0" in n for n in report.notes), "an open proposal is not news"


def test_a_shared_fix_task_is_not_proposed_while_a_sibling_bug_still_fails(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config
    from ddflow.services.roadmap_review import obsolete as OBS

    rows = [
        {
            "id": b,
            "state": "open",
            "tags": ["baseline-red"],
            "regression_tests": [test],
            "target": "fix-shared",
        }
        for b, test in (("B-green", GREEN_ID), ("B-red", RED_ID))
    ]

    def fake_runner(_repo, _cfg, _wanted, **_kw):
        import contextlib

        return contextlib.nullcontext(
            lambda _b, t: OBS.Recheck("passed" if t == GREEN_ID else "failed", commit="sha")
        )

    report = RO._judged(repo, Config.load(repo), rows, fake_runner)

    assert report.findings == []
    assert any("fix-shared" in n and "B-red" in n for n in report.notes)


def test_a_capped_out_sibling_holds_back_its_shared_fix_task(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config
    from ddflow.services.roadmap_review import obsolete as OBS

    rows = [
        {
            "id": b,
            "state": "open",
            "tags": ["baseline-red"],
            "regression_tests": [GREEN_ID],
            "target": "fix-shared",
        }
        for b in ("B-one", "B-two")
    ]

    def fake_runner(_repo, _cfg, _wanted, **_kw):
        import contextlib

        return contextlib.nullcontext(lambda _b, _t: OBS.Recheck("passed", commit="sha"))

    report = RO._judged(repo, Config.load(repo), rows[:1], fake_runner, siblings=rows)

    assert report.findings == []
    assert any("B-two" in n for n in report.notes)


def test_a_rejected_obsolete_proposal_is_not_rechecked_every_pass(repo):
    from ddflow.api import defs as DEFS
    from ddflow.api import roadmap_apply as RA
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config
    from ddflow.services.roadmap_review import classes as C
    from ddflow.services.roadmap_review import snapshot as S

    _project(repo)
    fix = _file_red_bug(repo, [GREEN_ID], "B-rejected")
    key = C.key_of("obsolete_baseline_red", [fix], None)
    (pid,) = RA._file_proposals(
        repo,
        [
            {
                "key": key,
                "kind": "obsolete_baseline_red",
                "ids": [fix],
                "detail": "d",
                "evidence": "e",
                "op": None,
            }
        ],
        "probe",
    )
    DEFS.def_update(repo, "proposal", pid, {"state": "rejected"}, agent="probe")
    st = _state(repo)
    asked: list[str] = []

    def fake_runner(_repo, _cfg, wanted, **_kw):
        import contextlib

        from ddflow.services.roadmap_review import obsolete as OBS

        asked.extend(wanted)
        return contextlib.nullcontext(lambda _b, _t: OBS.Recheck("passed", commit="x"))

    RO.findings(repo, Config.load(repo), st, S.snapshot(st), make_runner=fake_runner)

    assert asked == []


def test_an_untagged_open_bug_on_the_same_fix_task_holds_it_back(repo):
    """Every open bug on the fix task counts, whatever its tags or summary."""
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config
    from ddflow.services.roadmap_review import obsolete as OBS

    rows = [
        {
            "id": "B-green",
            "state": "open",
            "tags": ["baseline-red"],
            "regression_tests": [GREEN_ID],
            "target": "fix-shared",
        }
    ]
    siblings = [
        {"id": "B-green", "target": "fix-shared"},
        {"id": "B-plain", "target": "fix-shared"},
    ]

    def fake_runner(_repo, _cfg, _wanted, **_kw):
        import contextlib

        return contextlib.nullcontext(lambda _b, _t: OBS.Recheck("passed", commit="sha"))

    report = RO._judged(repo, Config.load(repo), rows, fake_runner, siblings=siblings)

    assert report.findings == []
    (note,) = [n for n in report.notes if "B-plain" in n]
    assert "not rechecked" in note and "did not pass" not in note


def test_the_pass_holds_a_fix_task_for_every_open_bug_that_names_it(repo):
    from ddflow.api import roadmap_obsolete as RO

    _project(repo)
    fix = _file_red_bug(repo, [GREEN_ID], "B-green")
    st = _state(repo)
    others = RO.open_bugs_by_task(st)

    assert [b["id"] for b in others if b["target"] == fix] == ["B-green"]


def test_a_decided_proposal_says_how_to_recheck_the_bug_again(repo):
    from ddflow.api import defs as DEFS
    from ddflow.api import roadmap_apply as RA
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config
    from ddflow.services.roadmap_review import classes as C
    from ddflow.services.roadmap_review import snapshot as S

    _project(repo)
    fix = _file_red_bug(repo, [GREEN_ID], "B-rejected")
    key = C.key_of("obsolete_baseline_red", [fix], None)
    finding = {
        "key": key,
        "kind": "obsolete_baseline_red",
        "ids": [fix],
        "detail": "d",
        "evidence": "e",
        "op": None,
    }
    (pid,) = RA._file_proposals(repo, [finding], "probe")
    DEFS.def_update(repo, "proposal", pid, {"state": "rejected"}, agent="probe")
    st = _state(repo)

    report = RO.findings(repo, Config.load(repo), st, S.snapshot(st))

    (note,) = [n for n in report.notes if "B-rejected" in n]
    assert pid in note and "rejected" in note and "expire" in note


# -- bounded groups and the next pass's resume point -----------------------------------------


def test_the_cap_never_splits_bugs_that_share_a_fix_task():
    """The bound counts fix tasks (proposals), so a shared task's bugs are rechecked together."""
    from ddflow.api import roadmap_obsolete as RO

    rows = [
        {
            "id": b,
            "state": "open",
            "tags": ["baseline-red"],
            "regression_tests": [GREEN_ID],
            "target": t,
        }
        for b, t in (("B-a1", "fix-a"), ("B-a2", "fix-a"), ("B-b1", "fix-b"))
    ]
    kept, rest, notes = RO._capped(rows, 1, 50)

    assert [r["id"] for r in kept] == ["B-a1", "B-a2"]
    assert rest == ["B-b1"]
    assert notes == []


def _rows(pairs):
    return [
        {
            "id": b,
            "state": "open",
            "tags": ["baseline-red"],
            "regression_tests": [GREEN_ID],
            "target": t,
        }
        for b, t in pairs
    ]


def test_groups_that_together_pass_max_bugs_per_run_go_in_separate_runs():
    from ddflow.api import roadmap_obsolete as RO

    rows = _rows((("B-a1", "fix-a"), ("B-a2", "fix-a"), ("B-b1", "fix-b"), ("B-b2", "fix-b")))
    kept, rest, notes = RO._capped(rows, 50, 3)

    assert [r["id"] for r in kept] == ["B-a1", "B-a2"]
    assert rest == ["B-b1", "B-b2"]
    assert notes == []


def test_an_oversized_group_runs_alone_and_the_run_says_so():
    from ddflow.api import roadmap_obsolete as RO

    rows = _rows((("B-a1", "fix-a"), ("B-a2", "fix-a"), ("B-a3", "fix-a"), ("B-b1", "fix-b")))
    kept, rest, notes = RO._capped(rows, 50, 2)

    assert [r["id"] for r in kept] == ["B-a1", "B-a2", "B-a3"]
    assert rest == ["B-b1"]
    (note,) = notes
    assert "fix-a" in note and "3" in note and "max_bugs_per_run" in note


def test_max_bugs_per_run_is_a_roadmap_knob_with_a_bounded_default():
    from ddflow.config import Config

    assert Config().roadmap.max_bugs_per_run == 50


def test_deferred_groups_come_first_on_the_next_pass():
    """A still-red group at the head must not starve the groups behind it."""
    from ddflow.api import roadmap_obsolete as RO

    rows = _rows(
        [(f"B-a{n}", "fix-a") for n in range(3)] + [(f"B-b{n}", "fix-b") for n in range(4)]
    )
    first, rest1, _n = RO._capped(rows, 50, 5)
    second, _rest2, _n = RO._capped(rows, 50, 5, start_after=first[-1]["target"])

    assert {r["target"] for r in first} == {"fix-a"} and rest1[0] == "B-b0"
    assert {r["target"] for r in second} == {"fix-b"}


def test_the_pass_records_where_the_next_pass_starts(repo):
    from ddflow.api import roadmap as R
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.services.roadmap_review import runs as RN

    _project(repo)
    fix = _file_red_bug(repo, [RED_ID], "B-red")
    assert R.review(repo, {"action": "run"}).exit == 0
    st = _state(repo)
    (last,) = [r for r in RN.runs(st) if r["subject"] == RN.PASS]

    assert last["evidence"]["obsolete_resume"] == fix
    assert RO.resume_point(st) == fix


def test_a_deferred_group_is_never_overtaken_by_a_smaller_one_behind_it():
    """The kept groups are a prefix of the rotated order, so the next pass resumes at the first
    deferred group (first-fit would keep C, defer B, and B would wait forever)."""
    from ddflow.api import roadmap_obsolete as RO

    rows = _rows(
        [
            ("B-a0", "fix-a"),
            ("B-a1", "fix-a"),
            ("B-b0", "fix-b"),
            ("B-b1", "fix-b"),
            ("B-c0", "fix-c"),
        ]
    )
    first, rest, _n = RO._capped(rows, 50, 3)
    second, _r, _n = RO._capped(rows, 50, 3, start_after=first[-1]["target"])

    assert [r["id"] for r in first] == ["B-a0", "B-a1"] and rest == ["B-b0", "B-b1", "B-c0"]
    assert [r["id"] for r in second] == ["B-b0", "B-b1", "B-c0"]
