"""The gate's reviewer loop applies the priority chain (DX-reviewer-failover): the first
reviewer returns 403, the second answers, the gate records the second; reviewers outside
the chain still run; no chain = every reviewer runs, as before."""

from __future__ import annotations

from types import SimpleNamespace

from ddflow.api.review import failover as FO
from ddflow.services import review as RV


def _run(revs, gate, c, tmp_path, one, say, **kw):
    ev = {}
    return list(FO.run_reviewers(revs, gate, c, tmp_path, one, say, ev, **kw)), ev


def rev(name):
    return RV.Reviewer(name=name, family=name, gates=["critic"])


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
    a, b = rev("a"), rev("b")
    calls = []

    def one(r):
        calls.append(r.name)
        return res(r, RV.UNAVAILABLE, "HTTP 403: quota") if r.name == "a" else res(r, RV.REVIEWED)

    pairs, ev = _run([a, b], "critic", cfg(default=["a", "b"]), tmp_path, one, lambda s: None)
    assert calls == ["a", "b"]
    assert [(r.name, x.status) for r, x in pairs] == [("b", RV.REVIEWED)]
    assert ev["failover"]["answered_by"] == "b" and ev["failover"]["chain"] == ["a", "b"]
    assert ev["failover"]["attempts"][0]["reviewer"] == "a"


def test_reviewers_outside_chain_still_run_and_no_chain_is_plain(tmp_path):
    a, b, c = rev("a"), rev("b"), rev("c")
    pairs, _ev = _run(
        [a, b, c],
        "critic",
        cfg(default=["a"]),
        tmp_path,
        lambda r: res(r, RV.REVIEWED),
        lambda s: None,
    )
    assert sorted(r.name for r, _ in pairs) == ["a", "b", "c"]
    plain, ev2 = _run(
        [rev("x"), rev("y")],
        "critic",
        cfg(),
        tmp_path,
        lambda r: res(r, RV.REVIEWED),
        lambda s: None,
    )
    assert [r.name for r, _ in plain] == ["x", "y"] and "failover" not in ev2


def test_gate_order_entry_limits_the_gate_to_the_named_reviewers(tmp_path):
    # A `gate_order` entry NAMES the gate: only those reviewers run (bug B96f607edf1 ran the
    # gate's other reviewers -- including a slow local model -- and merged their findings),
    # unlike `priority_default`, which forms a chain of the named reviewers but still runs
    # the unnamed ones.
    a, b, c = rev("a"), rev("b"), rev("c")
    calls = []

    def one(r):
        calls.append(r.name)
        return res(r, RV.REVIEWED)

    pairs, ev = _run(
        [a, b, c],
        "critic",
        cfg(order=["critic=a"]),
        tmp_path,
        one,
        lambda s: None,
    )
    assert calls == ["a"] and [(r.name, x.status) for r, x in pairs] == [("a", RV.REVIEWED)]
    assert ev["failover"]["chain"] == ["a"]


def test_gate_order_with_no_eligible_reviewer_records_unavailable(repo, log, monkeypatch):
    from helpers import git

    from ddflow.api import review as api
    from ddflow.core.model import fold

    log.append("task.added", "T1", {"title": "Review the change"})
    git(repo, "checkout", "-qb", "review-me")
    (repo / "change.py").write_text("changed = True\n", encoding="utf-8")
    git(repo, "add", "change.py")
    git(repo, "commit", "-qm", "Change")
    monkeypatch.setenv("DDFLOW_REVIEW_GATE_ORDER", '["critic=other-gate"]')
    monkeypatch.setattr(
        RV,
        "load_reviewers",
        lambda _repo: [
            rev("eligible"),
            RV.Reviewer(name="other-gate", gates=["rubber_duck"]),
        ],
    )
    calls = []
    monkeypatch.setattr(RV, "review", lambda reviewer, *_a, **_kw: calls.append(reviewer))

    result = api.review(repo, item="T1", gate="critic", branch="review-me")

    assert result.exit == 2
    assert result.data["outcome"] == "unavailable"
    assert "[review].gate_order" in result.reason and "other-gate" in result.reason
    assert calls == []
    recorded = fold(log.read_all()).items["T1"].gates["critic"]
    assert recorded.outcome == "unavailable"
    assert recorded.evidence["failover"]["chain"] == []


def test_whole_chain_down_gate_gets_unavailable(tmp_path):
    a, b = rev("a"), rev("b")
    calls = []

    def one(r):
        calls.append(r.name)
        return res(r, RV.UNAVAILABLE, "timeout")

    pairs, ev = _run([a, b], "critic", cfg(default=["a", "b"]), tmp_path, one, lambda s: None)
    assert calls == ["a", "b"]
    assert [x.status for _, x in pairs] == [RV.UNAVAILABLE]
    assert [t.get("reviewer") for t in ev["failover"]["attempts"]] == ["a", "b"]
    assert ev["failover"]["attempts"][0]["reason"] == "timeout"
    assert ev["failover"]["answered_by"] == ""


def test_rerun_never_fails_over(tmp_path):
    a = rev("a")
    calls = []

    def one(r):
        calls.append(r.name)
        return res(r, RV.UNAVAILABLE, "HTTP 429")

    pairs, ev = _run([a], "critic", cfg(), tmp_path, one, lambda s: None, rerun=True)
    assert calls == ["a"] and "failover" not in ev and len(pairs) == 1


def test_rerun_keeps_every_reviewer_even_with_a_gate_order_entry(tmp_path):
    # The gate_order restriction must not discard `rest` on a rerun, which re-runs the
    # recorded chunks with the reviewers that handled them (critic finding on the B96f607edf1
    # fix: `rest = []` was applied after the rerun branch and would re-run nobody).
    a, b = rev("a"), rev("b")
    calls = []

    def one(r):
        calls.append(r.name)
        return res(r, RV.REVIEWED)

    pairs, ev = _run(
        [a, b], "critic", cfg(order=["critic=a"]), tmp_path, one, lambda s: None, rerun=True
    )
    assert calls == ["a", "b"] and len(pairs) == 2
    assert {r.name for r, _ in pairs} == {"a", "b"} and "failover" not in ev


def test_rerun_stops_later_reviewers_when_caller_stops(tmp_path):
    calls = []

    def one(r):
        calls.append(r.name)
        return res(r, RV.REVIEWED)

    for _r, _ in FO.run_reviewers(
        [rev("a"), rev("b")], "critic", cfg(), tmp_path, one, lambda s: None, {}, rerun=True
    ):
        break  # the caller refuses on the first result
    assert calls == ["a"]


def test_chain_reviewer_is_not_also_marked_degraded():
    from ddflow.api.review import run as RUN

    r = rev("a")
    out = res(r, RV.UNAVAILABLE, "HTTP 403")
    out.degraded = "HTTP 403"
    ev = {"failover": {"chain": ["a"]}}
    RUN._note_degraded(out, r, "critic", 3600, ev, lambda s: None)
    assert "review_degraded" not in ev
    plain = {}
    RUN._note_degraded(out, rev("z"), "critic", 3600, plain, lambda s: None)
    assert plain["review_degraded"]


def test_gate_order_does_not_print_excluded_reviewers_in_order_line(repo, log, monkeypatch):
    from helpers import git

    from ddflow.api import review as api

    log.append("task.added", "T1", {"title": "Review the change"})
    git(repo, "checkout", "-qb", "review-me")
    (repo / "change.py").write_text("changed = True\n", encoding="utf-8")
    git(repo, "add", "change.py")
    git(repo, "commit", "-qm", "Change")
    monkeypatch.setattr(
        RV,
        "load_reviewers",
        lambda _repo: [
            RV.Reviewer(name="slow", model="grok-4.7", family="xai", gates=["critic"], priority=90),
            RV.Reviewer(
                name="fast",
                model="gemini-3.5-flash-lite",
                family="google",
                gates=["critic"],
                priority=10,
            ),
            RV.Reviewer(
                name="other",
                model="kimi-k2",
                family="moonshot",
                gates=["critic"],
                priority=1,
            ),
        ],
    )
    calls = []
    monkeypatch.setattr(
        RV,
        "review",
        lambda r, *_a, **_kw: calls.append(r.name) or res(r, RV.REVIEWED),
    )

    for order_spec in ('["critic=slow"]', '["critic=slow,fast"]'):
        calls.clear()
        monkeypatch.setenv("DDFLOW_REVIEW_GATE_ORDER", order_spec)
        result = api.review(
            repo, item="T1", gate="critic", branch="review-me", force=True, reason="test"
        )
        assert result.exit == 0
        assert calls == ["slow"]
        order_lines = [
            line for line in result.data["text"].splitlines() if line.startswith("→ order ")
        ]
        assert order_lines == [], f"unexpected order line for {order_spec}: {order_lines}"


def test_priority_default_chain_keeps_chain_order_end_to_end(repo, log, monkeypatch):
    from helpers import git

    from ddflow.api import review as api

    log.append("task.added", "T1", {"title": "Review the change"})
    git(repo, "checkout", "-qb", "review-me")
    (repo / "change.py").write_text("changed = True\n", encoding="utf-8")
    git(repo, "add", "change.py")
    git(repo, "commit", "-qm", "Change")
    monkeypatch.setenv("DDFLOW_REVIEW_PRIORITY_DEFAULT", '["slow"]')
    monkeypatch.setenv("DDFLOW_AGENT_FAMILY", "google")
    # every reviewer runs, so the whole order shows (the round would stop after "other")
    monkeypatch.setenv("DDFLOW_REVIEW_ENOUGH_REVIEWS", "0")
    monkeypatch.setattr(
        RV,
        "load_reviewers",
        lambda _repo: [
            RV.Reviewer(name="slow", model="grok-4.7", family="xai", gates=["critic"], priority=90),
            RV.Reviewer(
                name="other", model="kimi-k2", family="moonshot", gates=["critic"], priority=50
            ),
            RV.Reviewer(
                name="fast",
                model="gemini-3.5-flash-lite",
                family="google",
                gates=["critic"],
                priority=10,
            ),
        ],
    )
    calls = []
    monkeypatch.setattr(
        RV,
        "review",
        lambda r, *_a, **_kw: calls.append(r.name) or res(r, RV.REVIEWED),
    )

    result = api.review(repo, item="T1", gate="critic", branch="review-me")

    assert result.exit == 0
    assert calls == ["other", "fast", "slow"]
    order_lines = [line for line in result.data["text"].splitlines() if line.startswith("→ order ")]
    assert order_lines == ["→ order (cross-family first, then priority): other, fast, slow"]
