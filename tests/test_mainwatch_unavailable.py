"""An UNAVAILABLE post-merge check is not a failure: main stays unknown (B3227b88c1a).

`ci on main: could not run` was recorded as `ci.result ok=false status=unavailable`; the streak
of failed checks counted it, `ddflow main` said "main is RED ... a failed post-merge check" and
`[merge].when_main_red = hold` stopped every later merge, until someone re-ran ci on main by hand.
"""

from __future__ import annotations

from types import SimpleNamespace

from ddflow.services import mainwatch as MW


def _st(*results):
    return SimpleNamespace(ci_results=list(results), bugs={})


def _r(stage="merge", ok=False, status="", sha="a", **extra):
    return {"stage": stage, "ok": ok, "status": status, "sha": sha, "checks": [], **extra}


def test_an_unavailable_check_is_no_streak():
    chk = MW._check_evidence(_st(_r(status="unavailable")), None)
    assert chk.red is False


def test_unavailable_between_a_pass_and_nothing_stays_unknown():
    st = _st(_r(ok=True, status="passed", sha="a"), _r(status="unavailable", sha="b"))
    assert MW._check_evidence(st, None).red is False


def test_a_real_failure_still_counts_and_an_unavailable_one_after_it_does_not_hide_it():
    failed = _r(status="failed", sha="b", checks=[{"id": "ruff", "ok": False}])
    chk = MW._check_evidence(_st(failed, _r(status="unavailable", sha="c")), None)
    assert chk.ids == ("ruff",)
