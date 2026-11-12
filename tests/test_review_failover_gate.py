"""The gate's reviewer loop applies the priority chain (DX-reviewer-failover): the first
reviewer returns 403, the second answers, the gate records the second; reviewers outside
the chain still run; no chain = every reviewer runs, as before."""

from __future__ import annotations

from types import SimpleNamespace

from ddflow.api.review import failover as FO
from ddflow.services import review as RV


def rev(name, priority=None):
    return RV.Reviewer(name=name, family=name, priority=priority, gates=["critic"])


def res(r, status, reason=""):
    return RV.ReviewResult(
        reviewer=r.name, model="m", family=r.family, status=status, reason=reason
    )


def cfg(default=(), order=()):
    return SimpleNamespace(
        review=SimpleNamespace(
            priority_default=list(default),
            gate_order=list(order),
            failover_cooldown_s=300,
            failover_retries=0,
        )
    )


def test_first_403_second_answers_gate_records_second(tmp_path):
    a, b = rev("a", 1), rev("b", 2)
    calls = []

    def one(r):
        calls.append(r.name)
        return res(r, RV.UNAVAILABLE, "HTTP 403: quota") if r.name == "a" else res(r, RV.REVIEWED)

    pairs, ev = FO.run_reviewers([a, b], "critic", cfg(), tmp_path, one, lambda s: None)
    assert calls == ["a", "b"]
    assert [(r.name, x.status) for r, x in pairs] == [("b", RV.REVIEWED)]
    assert ev["failover"]["answered_by"] == "b"
    assert ev["failover"]["attempts"][0]["reviewer"] == "a"


def test_reviewers_outside_chain_still_run_and_no_chain_is_plain(tmp_path):
    a, b, c = rev("a", 1), rev("b"), rev("c")
    pairs, _ev = FO.run_reviewers(
        [a, b, c], "critic", cfg(), tmp_path, lambda r: res(r, RV.REVIEWED), lambda s: None
    )
    assert sorted(r.name for r, _ in pairs) == ["a", "b", "c"]
    plain, ev2 = FO.run_reviewers(
        [rev("x"), rev("y")],
        "critic",
        cfg(),
        tmp_path,
        lambda r: res(r, RV.REVIEWED),
        lambda s: None,
    )
    assert [r.name for r, _ in plain] == ["x", "y"] and "failover" not in ev2


def test_whole_chain_down_gate_gets_unavailable(tmp_path):
    a, b = rev("a", 1), rev("b", 2)
    pairs, ev = FO.run_reviewers(
        [a, b],
        "critic",
        cfg(),
        tmp_path,
        lambda r: res(r, RV.UNAVAILABLE, "timeout"),
        lambda s: None,
    )
    assert [x.status for _, x in pairs] == [RV.UNAVAILABLE]
    assert ev["failover"]["answered_by"] == ""


def test_rerun_never_fails_over(tmp_path):
    a, b = rev("a", 1), rev("b", 2)
    calls = []

    def one(r):
        calls.append(r.name)
        return res(r, RV.UNAVAILABLE, "HTTP 429")

    pairs, ev = FO.run_reviewers([a], "critic", cfg(), tmp_path, one, lambda s: None, rerun=True)
    assert calls == ["a"] and "failover" not in ev and len(pairs) == 1
