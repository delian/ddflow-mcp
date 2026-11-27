"""B1f7c53e77e: passing baseline-red regressions become proposals, never automatic closes."""

from __future__ import annotations

import importlib
import importlib.util

from ddflow.services.roadmap_review import classes as C


def _module():
    spec = importlib.util.find_spec("ddflow.services.roadmap_review.obsolete")
    assert spec is not None, "B1f7c53e77e: the baseline-red detector is missing"
    return importlib.import_module("ddflow.services.roadmap_review.obsolete")


def _bug(bug_id="B-red", **changes):
    bug = {
        "id": bug_id,
        "state": "open",
        "tags": ["baseline-red"],
        "regression_tests": ["tests/test_red.py::test_still_red"],
    }
    bug.update(changes)
    return bug


def test_a_passing_recorded_red_is_an_evidence_backed_proposal():
    OBS = _module()
    calls = []

    def passing(bug_id, test_id):
        calls.append((bug_id, test_id))
        return OBS.Recheck("passed", commit="a61e45e5d6f1")

    report = OBS.baseline_red([_bug()], passing)

    assert calls == [("B-red", "tests/test_red.py::test_still_red")]
    (finding,) = report.findings
    assert finding.kind == "obsolete_baseline_red"
    assert finding.cls == C.CLS_PROPOSAL
    assert finding.ids == ("B-red",)
    assert finding.op is None, "closing a bug requires the operator's approval route"
    assert "a61e45e5d6f1" in finding.evidence
    assert "no longer reproduces" in finding.detail
    assert report.notes == []


def test_a_test_that_still_fails_is_not_obsolete():
    OBS = _module()

    report = OBS.baseline_red(
        [_bug()], lambda _bug, _test: OBS.Recheck("failed", commit="a61e45e5d6f1")
    )

    assert report.findings == []
    assert report.notes == []


def test_an_unavailable_recheck_is_never_a_pass_and_is_reported():
    OBS = _module()

    report = OBS.baseline_red(
        [_bug()], lambda _bug, _test: OBS.Recheck("unavailable", detail="runner missing")
    )

    assert report.findings == []
    assert len(report.notes) == 1
    assert "B-red" in report.notes[0]
    assert "tests/test_red.py::test_still_red" in report.notes[0]
    assert "runner missing" in report.notes[0]


def test_every_named_regression_must_pass_before_proposing_closure():
    OBS = _module()
    calls = []

    def mixed(_bug, test):
        calls.append(test)
        return OBS.Recheck("passed" if test.endswith("one") else "failed", commit="base-sha")

    bug = _bug(regression_tests=["tests/test_red.py::one", "tests/test_red.py::two"])
    report = OBS.baseline_red([bug], mixed)

    assert calls == ["tests/test_red.py::one", "tests/test_red.py::two"]
    assert report.findings == []


def test_scalar_and_blank_regression_fields_keep_whole_test_ids():
    OBS = _module()
    calls = []

    def passing(_bug, test):
        calls.append(test)
        return OBS.Recheck("passed", commit="base-sha")

    bugs = [
        _bug("B-scalar", regression_tests="tests/test_red.py::scalar"),
        _bug(
            "B-fallback",
            regression_tests=[None, "  "],
            regression_test="tests/test_red.py::fallback",
        ),
    ]
    report = OBS.baseline_red(bugs, passing)

    assert calls == ["tests/test_red.py::scalar", "tests/test_red.py::fallback"]
    assert {finding.ids[0] for finding in report.findings} == {"B-scalar", "B-fallback"}


def test_a_scalar_non_baseline_tag_never_matches_baseline_red():
    OBS = _module()
    calls = []

    report = OBS.baseline_red(
        [_bug(tags="non-baseline-red")],
        lambda *args: calls.append(args) or OBS.Recheck("passed"),
    )

    assert calls == []
    assert report.findings == []


def test_invalid_bug_ids_are_never_rechecked():
    OBS = _module()
    calls = []

    report = OBS.baseline_red(
        [_bug(None), _bug(["B-list"])],
        lambda *args: calls.append(args) or OBS.Recheck("passed", commit="base-sha"),
    )

    assert calls == []
    assert report.findings == []


def test_all_passing_rechecks_must_share_one_named_commit():
    OBS = _module()

    report = OBS.baseline_red(
        [_bug(regression_tests=["tests/test_red.py::one", "tests/test_red.py::two"])],
        lambda _bug, test: OBS.Recheck("passed", commit="A" if test.endswith("one") else "B"),
    )

    assert report.findings == []
    assert len(report.notes) == 1
    assert "A" in report.notes[0] and "B" in report.notes[0]


def test_equivalent_commit_whitespace_is_normalized():
    OBS = _module()
    bug = _bug(regression_tests=["tests/test_red.py::one", "tests/test_red.py::two"])

    report = OBS.baseline_red(
        [bug],
        lambda _bug, test: OBS.Recheck(
            "passed", commit="base-sha" if test.endswith("one") else "base-sha\n"
        ),
    )

    assert len(report.findings) == 1
    assert report.findings[0].evidence.endswith("passed on base-sha")
    assert report.notes == []


def test_all_passes_on_one_commit_produce_one_proposal_per_bug():
    OBS = _module()
    bug = _bug(regression_tests=["tests/test_red.py::one", "tests/test_red.py::two"])

    report = OBS.baseline_red([bug], lambda _bug, _test: OBS.Recheck("passed", commit="base-sha"))

    assert len(report.findings) == 1
    assert report.findings[0].ids == ("B-red",)
    assert "one" in report.findings[0].evidence and "two" in report.findings[0].evidence


def test_a_pass_without_its_checked_commit_is_not_evidence():
    OBS = _module()

    report = OBS.baseline_red([_bug()], lambda *_args: OBS.Recheck("passed"))

    assert report.findings == []
    assert len(report.notes) == 1
    assert "commit" in report.notes[0]


def test_an_exact_scalar_baseline_tag_is_rechecked_once():
    OBS = _module()
    calls = []

    report = OBS.baseline_red(
        [_bug(tags="baseline-red")],
        lambda *args: calls.append(args) or OBS.Recheck("passed", commit="base-sha"),
    )

    assert calls == [("B-red", "tests/test_red.py::test_still_red")]
    assert len(report.findings) == 1


def test_unjudgeable_bug_rows_are_notes_not_a_vacuous_clean_scan():
    OBS = _module()

    report = OBS.baseline_red(
        [{"id": "B-thin"}, _bug("B-no-test-fields", regression_tests=None)],
        lambda *_args: OBS.Recheck("passed", commit="base-sha"),
    )

    assert report.findings == []
    assert len(report.notes) == 2
    assert "B-thin" in report.notes[0] and "state" in report.notes[0]
    assert "B-no-test-fields" in report.notes[1] and "regression" in report.notes[1]


def test_runner_io_errors_are_contained_and_reported_per_test():
    OBS = _module()

    def flaky(bug_id, _test):
        if bug_id == "B-error":
            raise OSError("runner unavailable")
        return OBS.Recheck("passed", commit="base-sha")

    report = OBS.baseline_red([_bug("B-error"), _bug("B-pass")], flaky)

    assert [finding.ids for finding in report.findings] == [("B-pass",)]
    assert len(report.notes) == 1
    assert "B-error" in report.notes[0] and "runner unavailable" in report.notes[0]


def test_only_open_baseline_red_bugs_with_regressions_are_rechecked():
    OBS = _module()
    calls = []
    bugs = [
        _bug("B-fixed", state="fixed"),
        _bug("B-other", tags=[]),
        _bug("B-no-test", regression_tests=[]),
    ]

    report = OBS.baseline_red(bugs, lambda *args: calls.append(args))

    assert calls == []
    assert report.findings == []
    assert report.notes == []
