"""B1f7c53e77e: the periodic roadmap review rechecks open baseline-red bugs on the base.

The detector (`services.roadmap_review.obsolete`) judges; these tests cover what the operator
asked for on top of it (2026-11-26, widen the fix): the failing test ids a baseline-red bug was
filed with are machine-readable, a real runner rechecks them in a scratch checkout of the base,
and `ddflow roadmap review run` -- the scheduled pass -- files every candidate as a PROPOSAL on
the bug's fix task. Nothing is ever closed or abandoned automatically.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from conftest import run_cli

from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import baseline_summary as BS

RED_ID = "tests/test_red.py::test_red"
GREEN_ID = "tests/test_red.py::test_green"
#: The header pytest prints before its short test summary (`-rA`); only what follows it counts.
SUMMARY = "=========================== short test summary info ============================\n"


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


# -- a real recheck in a scratch checkout of the base -----------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _project(repo: Path) -> str:
    """An initialised project whose unit_tests gate runs pytest; one red and one green test on
    main. Returns main's sha."""
    run_cli(repo, "init")
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider"
    code, _out, err = run_cli(repo, "config", "--set", "gate.unit_tests.command", cmd)
    assert code == 0, err
    tests = repo / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "test_red.py").write_text(
        "def test_red():\n    assert False\n\n\ndef test_green():\n    assert True\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "tests")
    return _git(repo, "rev-parse", "HEAD")


def _state(repo: Path):
    return fold(EventLog(repo, "probe").read_all(), strict=False)


def _file_red_bug(repo: Path, ids: list[str], bug_id: str = "B-red") -> str:
    from ddflow.api.knowledge.bugs import bug_found

    out = bug_found(
        repo,
        id=bug_id,
        agent="probe",
        severity="high",
        tags="baseline-red",
        globs=["tests/test_red.py"],
        summary=BS.summary_text("main", _git(repo, "rev-parse", "HEAD"), ids, "T", "ci"),
    )
    assert out.exit == 0, out.reason
    return str(out.data.get("fix_task") or _state(repo).bugs[bug_id].fix_task)


def test_the_runner_reports_a_passing_red_with_the_base_commit(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    sha = _project(repo)
    with RO.runner(repo, Config.load(repo), {"B-green": [GREEN_ID]}) as recheck:
        outcome = recheck("B-green", GREEN_ID)

    assert outcome.status == "passed"
    assert outcome.commit == sha


def test_the_runner_reports_a_still_failing_red_as_failed(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    with RO.runner(repo, Config.load(repo), {"B-red": [RED_ID, GREEN_ID]}) as recheck:
        red, green = recheck("B-red", RED_ID), recheck("B-red", GREEN_ID)

    assert red.status == "failed"
    assert green.status == "passed", "the run is not fail-fast: the green id did pass"


def test_a_test_the_base_no_longer_has_is_never_a_pass(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    gone = "tests/test_red.py::test_deleted"
    with RO.runner(repo, Config.load(repo), {"B-gone": [gone]}) as recheck:
        outcome = recheck("B-gone", gone)

    assert outcome.status == "unavailable"
    assert outcome.detail


def test_a_skipped_id_beside_a_parametrised_pass_is_never_a_pass(repo):
    """'2 passed, 1 skipped' for two named ids: the total alone would read as all passed."""
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    ids = ["tests/test_red.py::test_green", "tests/test_red.py::test_skipped"]
    text = SUMMARY + (
        "PASSED tests/test_red.py::test_green[a]\n"
        "PASSED tests/test_red.py::test_green[b]\n"
        "SKIPPED [1] tests/test_red.py:9: unconditional skip\n"
        "2 passed, 1 skipped in 0.1s\n"
    )

    def fake_run(_g, _where):
        return "passed", {"summary": ["2 passed, 1 skipped in 0.1s"], "output_text": text}

    with RO.runner(repo, Config.load(repo), {"B": ids}, run=fake_run) as recheck:
        green, skipped = (recheck("B", i) for i in ids)

    assert green.status == "unavailable", "a skip cannot be pinned to one id: no verdict"
    assert skipped.status == "unavailable"


def test_a_skipped_id_in_a_failing_run_is_never_a_pass(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    ids = [RED_ID, "tests/test_red.py::test_skipped"]

    def fake_run(_g, _where):
        text = SUMMARY + f"SKIPPED [1] tests/test_red.py:9: skip\nFAILED {RED_ID} - assert False\n"
        return "failed", {"failed_tests": [RED_ID], "output_text": text}

    with RO.runner(repo, Config.load(repo), {"B": ids}, run=fake_run) as recheck:
        red, skipped = (recheck("B", i) for i in ids)

    assert red.status == "failed"
    assert skipped.status == "unavailable"


def test_without_a_unit_tests_gate_the_recheck_is_unavailable_not_a_pass(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    run_cli(repo, "init")
    cfg = Config.load(repo)
    with RO.runner(repo, cfg, {"B": [GREEN_ID]}, gates={}) as recheck:
        outcome = recheck("B", GREEN_ID)

    assert outcome.status == "unavailable"
    assert "unit_tests" in outcome.detail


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


# -- each id has its own verdict; one proposal per fix task; open proposals are not rerun ------


def test_a_named_file_that_collects_nothing_is_never_a_pass_beside_a_passing_id(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    (repo / "tests" / "test_empty.py").write_text("# its tests were removed\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "empty test file")
    ids = ["tests/test_red.py::test_green", "tests/test_empty.py"]
    with RO.runner(repo, Config.load(repo), {"B": ids}) as recheck:
        green, empty = (recheck("B", i) for i in ids)

    assert green.status == "passed"
    assert empty.status == "unavailable"


def test_an_id_that_only_errors_on_the_base_is_no_verdict(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)

    def fake_run(_g, _where):
        return "failed", {
            "failed_tests": [GREEN_ID],
            "errored_tests": [GREEN_ID],
            "output_text": SUMMARY + f"ERROR {GREEN_ID} - fixture boom\n1 error in 0.1s\n",
        }

    with RO.runner(repo, Config.load(repo), {"B": [GREEN_ID]}, run=fake_run) as recheck:
        outcome = recheck("B", GREEN_ID)

    assert outcome.status == "unavailable"
    assert "ERROR" in outcome.detail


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


def test_ids_that_fail_only_together_still_fail(repo):
    """One run per bug: tests that interfere are rechecked as the red saw them."""
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    (repo / "tests" / "test_pair.py").write_text(
        "STATE = []\n\n\ndef test_a():\n    STATE.append(1)\n\n\n"
        "def test_b():\n    assert not STATE\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "interfering pair")
    ids = ["tests/test_pair.py::test_a", "tests/test_pair.py::test_b"]
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider -p no:randomly"
    run_cli(repo, "config", "--set", "gate.unit_tests.command", cmd)
    with RO.runner(repo, Config.load(repo), {"B": ids}) as recheck:
        a, b = (recheck("B", i) for i in ids)

    assert a.status == "passed"
    assert b.status == "failed"


def test_each_bug_costs_one_run_whatever_its_id_count(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    runs: list[str] = []

    def fake_run(g, _where):
        runs.append(g.command)
        return "passed", {"output_text": "PASSED x\n"}

    wanted = {"B1": [GREEN_ID, RED_ID, "tests/test_red.py"], "B2": [GREEN_ID]}
    with RO.runner(repo, Config.load(repo), wanted, run=fake_run) as recheck:
        for bug, ids in wanted.items():
            for i in ids:
                recheck(bug, i)

    assert len(runs) == 2
    assert all(c.endswith(" -rA") for c in runs)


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


def test_a_balanced_parameter_holding_test_paths_stays_one_id():
    ids = [
        "tests/test_sweep.py::test_run[tests/test_a.py::test_x, tests/test_b.py::test_y]",
        "tests/test_other.py::test_z",
    ]
    text = BS.summary_text("main", "e2a6353240aa", ids, "fix-X", "ci")

    assert BS.ids_of_summary(text) == ids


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


def test_a_second_recheck_on_an_unchanged_base_still_reads_its_results(repo):
    """plan then run: the gate result cache must not hand back a run without its output."""
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    run_cli(repo, "config", "--set", "resultcache.enabled", "true")
    cfg = Config.load(repo)
    outcomes = []
    for _ in range(2):
        with RO.runner(repo, cfg, {"B": [GREEN_ID]}) as recheck:
            outcomes.append(recheck("B", GREEN_ID).status)

    assert outcomes == ["passed", "passed"]


def test_a_skip_in_a_named_file_keeps_the_file_id_from_passing(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    ids = ["tests/test_red.py"]
    text = SUMMARY + (
        "PASSED tests/test_red.py::test_green\nSKIPPED [1] tests/test_red.py:12: needs db\n"
    )

    def fake_run(_g, _where):
        return "passed", {"output_text": text}

    with RO.runner(repo, Config.load(repo), {"B": ids}, run=fake_run) as recheck:
        outcome = recheck("B", ids[0])

    assert outcome.status == "unavailable"
    assert "SKIPPED" in outcome.detail


def test_top_level_commas_and_stray_brackets_inside_one_id_keep_it_whole():
    ids = [
        "tests/test_x.py::TestX::test_y (i=1, j=2)",
        "tests/test_a.py::test_x[a], [b]",
        "tests/test_q.py::test_red",
    ]
    text = BS.summary_text("main", "e2a6353240aa", ids, "fix-X", "ci")

    assert BS.ids_of_summary(text) == ids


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


def test_a_pass_lookalike_printed_by_a_test_is_not_a_result(repo):
    """Only pytest's short test summary counts, not status-shaped lines a test printed."""
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    skipped = "tests/test_red.py::test_skipped"
    printed = f"PASSED {skipped}\n"
    summary = SUMMARY + "SKIPPED [1] tests/test_red.py:9: skip\n1 skipped in 0.1s\n"

    def fake_run(_g, _where):
        return "passed", {"output_text": printed + summary}

    def no_summary(_g, _where):
        return "passed", {"output_text": printed}

    for run in (fake_run, no_summary):
        with RO.runner(repo, Config.load(repo), {"B": [skipped]}, run=run) as recheck:
            assert recheck("B", skipped).status == "unavailable"


def test_a_skip_reported_from_another_file_still_blocks_a_file_id(repo):
    """pytest names the frame that called skip (a conftest, a helper), not the test's file."""
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    text = SUMMARY + (
        "PASSED tests/test_red.py::test_green\nSKIPPED [1] tests/conftest.py:8: needs db\n"
    )

    def fake_run(_g, _where):
        return "passed", {"output_text": text}

    with RO.runner(repo, Config.load(repo), {"B": ["tests/test_red.py"]}, run=fake_run) as rc:
        assert rc("B", "tests/test_red.py").status == "unavailable"


def test_a_result_reason_mentioning_the_header_does_not_restart_the_summary(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    text = SUMMARY + (
        f"FAILED {RED_ID} - AssertionError: short test summary info missing\nPASSED {GREEN_ID}\n"
    )

    def fake_run(_g, _where):
        return "failed", {"output_text": text, "failed_tests": [RED_ID]}

    with RO.runner(repo, Config.load(repo), {"B": [RED_ID]}, run=fake_run) as rc:
        assert rc("B", RED_ID).status == "failed"


def test_a_file_id_is_never_a_pass_when_the_run_deselected_tests(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    text = SUMMARY + f"PASSED {GREEN_ID}\n= 1 passed, 1 deselected in 0.1s =\n"

    def fake_run(_g, _where):
        return "passed", {"output_text": text, "summary": ["1 passed, 1 deselected in 0.1s"]}

    with RO.runner(repo, Config.load(repo), {"B": ["tests/test_red.py"]}, run=fake_run) as rc:
        outcome = rc("B", "tests/test_red.py")

    assert outcome.status == "unavailable"
    assert "deselected" in outcome.detail


def test_a_parameter_skipped_or_deselected_beside_a_passing_one_is_no_verdict(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    tails = (
        "SKIPPED [1] tests/test_red.py:3: needs db\n",
        "= 1 passed, 1 deselected in 0.1s =\n",
    )
    for tail in tails:
        text = SUMMARY + f"PASSED {GREEN_ID}[a]\n" + tail

        def fake_run(_g, _where, text=text):
            return "passed", {"output_text": text}

        with RO.runner(repo, Config.load(repo), {"B": [GREEN_ID]}, run=fake_run) as rc:
            assert rc("B", GREEN_ID).status == "unavailable"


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


def test_the_summary_gives_back_the_base_it_was_filed_against():
    text = BS.summary_text("release", "e2a6353240aa", [GREEN_ID], "fix-X", "ci")

    assert BS.base_of_summary(text) == "release"
    assert BS.base_of_summary("free prose") == ""


def test_a_bug_filed_against_another_base_is_rechecked_on_that_base(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    _git(repo, "branch", "release")  # release keeps the red test
    (repo / "tests" / "test_red.py").write_text("def test_red():\n    assert True\n")
    _git(repo, "commit", "-qam", "red fixed on main only")
    wanted = {"B-main": [RED_ID], "B-release": [RED_ID]}
    bases = {"B-main": "main", "B-release": "release"}
    with RO.runner(repo, Config.load(repo), wanted, bases=bases) as recheck:
        on_main, on_release = recheck("B-main", RED_ID), recheck("B-release", RED_ID)

    assert on_main.status == "passed"
    assert on_release.status == "failed"
    assert on_release.commit == _git(repo, "rev-parse", "release")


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


def test_a_unit_tests_gate_with_no_command_never_runs_a_recheck(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config
    from ddflow.services.gates.defs import load_gates

    run_cli(repo, "init")
    (repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\ntestpaths = ['tests']\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_red.py").write_text("def test_green():\n    pass\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "a pytest project with no unit_tests command")
    cfg = Config.load(repo)
    gates = load_gates(repo, cfg)
    assert not gates["unit_tests"].is_command_gate
    ran: list[str] = []

    def fake_run(g, _where):
        ran.append(g.command)
        return "passed", {}

    with RO.runner(repo, cfg, {"B": [GREEN_ID]}, gates=gates, run=fake_run) as recheck:
        outcome = recheck("B", GREEN_ID)

    assert outcome.status == "unavailable" and "no unit_tests command" in outcome.detail
    assert ran == []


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


def test_a_configured_non_pytest_command_is_never_swapped_for_pytest(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    (repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\ntestpaths = ['tests']\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "the base declares pytest")
    run_cli(repo, "config", "--set", "gate.unit_tests.command", "make test")
    ran: list[str] = []

    def fake_run(g, _where):
        ran.append(g.command)
        return "passed", {}

    with RO.runner(repo, Config.load(repo), {"B": [GREEN_ID]}, run=fake_run) as recheck:
        outcome = recheck("B", GREEN_ID)

    assert outcome.status == "unavailable" and "does not run pytest" in outcome.detail
    assert ran == []
