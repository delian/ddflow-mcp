"""Ordered reviewer priority and failover (DX-reviewer-failover).

No endpoint is contacted: the call to a reviewer is a stand-in returning ReviewResults."""

from __future__ import annotations

from ddflow.services import review as RV
from ddflow.services import review_priority as RP


def rev(name, family="x", gates=("critic",)):
    return RV.Reviewer(name=name, family=family, gates=list(gates))


def res(r, status, reason="", findings=0):
    out = RV.ReviewResult(reviewer=r.name, model="m", family=r.family, status=status, reason=reason)
    out.findings = [RV.Finding("HIGH", "t")] * findings
    return out


class Clock:
    def __init__(self):
        self.t = 1000.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def run(chain, script, tmp_path, clock=None, **kw):
    clock = clock or Clock()
    calls = []

    def call(r):
        calls.append(r.name)
        return script[r.name].pop(0) if isinstance(script[r.name], list) else script[r.name](r)

    knobs = RP.Knobs(cooldown_s=kw.pop("cooldown_s", 300), max_retries=kw.pop("max_retries", 1))
    out = RP.run_chain(
        chain,
        call,
        knobs=knobs,
        store=RP.CoolDowns(tmp_path / "cd.json"),
        now=clock.now,
        sleep=clock.sleep,
        say=lambda s: None,
    )
    return out, calls, clock


def test_403_then_timeout_then_third_answers(tmp_path):
    a, b, c = rev("a"), rev("b"), rev("c")
    script = {
        "a": [res(a, RV.UNAVAILABLE, "HTTP 403: quota")],
        "b": [res(b, RV.UNAVAILABLE, "DID NOT CONVERGE: no answer")],
        "c": [res(c, RV.REVIEWED)],
    }
    out, calls, _ = run([a, b, c], script, tmp_path)
    assert out.answer.reviewer == "c" and calls == ["a", "b", "c"]
    names = [t["reviewer"] for t in out.evidence["attempts"]]
    assert names == ["a", "b", "c"]
    assert out.evidence["attempts"][0]["reason"].startswith("HTTP 403")
    assert out.evidence["answered_by"] == "c"


def test_cooldown_skips_then_expiry_returns_first(tmp_path):
    a, b = rev("a"), rev("b")
    clock = Clock()
    script = {"a": [res(a, RV.UNAVAILABLE, "HTTP 429")], "b": [res(b, RV.REVIEWED)] * 2}
    run([a, b], script, tmp_path, clock)
    # within the cool-down the failed reviewer is skipped, with the reason recorded
    script2 = {"a": [], "b": [res(b, RV.REVIEWED)]}
    out, calls, _ = run([a, b], script2, tmp_path, clock)
    assert calls == ["b"] and out.evidence["attempts"][0]["skipped"].startswith("cooling down")
    clock.t += 301
    script3 = {"a": [res(a, RV.REVIEWED)], "b": []}
    out, calls, _ = run([a, b], script3, tmp_path, clock)
    assert calls == ["a"] and out.answer.reviewer == "a"


def test_leaked_key_403_is_unavailable_and_fails_over(tmp_path):
    a, b = rev("a"), rev("b")
    script = {
        "a": [res(a, RV.UNAVAILABLE, "HTTP 403: Your API key was reported as leaked")],
        "b": [res(b, RV.REVIEWED)],
    }
    out, calls, _ = run([a, b], script, tmp_path)
    assert calls == ["a", "b"] and out.answer.reviewer == "b"


def test_reviewed_with_findings_is_never_failed_over(tmp_path):
    a, b = rev("a"), rev("b")
    script = {"a": [res(a, RV.REVIEWED, findings=2)], "b": []}
    out, calls, _ = run([a, b], script, tmp_path)
    assert calls == ["a"] and len(out.answer.findings) == 2


def test_all_down_retries_after_cooldown_then_unavailable(tmp_path):
    a, b = rev("a"), rev("b")
    down = lambda r: res(r, RV.UNAVAILABLE, "unreachable: refused")  # noqa: E731
    clock = Clock()
    times = []

    def timed(r):
        times.append(clock.now())
        return down(r)

    out, calls, clock = run([a, b], {"a": timed, "b": timed}, tmp_path, clock=clock, max_retries=1)
    assert calls == ["a", "b", "a", "b"] and clock.t >= 1300
    assert times[2] - times[0] >= 300 and times[3] - times[1] >= 300  # retried after the cool-down
    assert out.answer.status == RV.UNAVAILABLE
    assert any(t.get("retry") for t in out.evidence["attempts"])


def test_retry_recovers_the_first(tmp_path):
    a, b = rev("a"), rev("b")
    script = {
        "a": [res(a, RV.UNAVAILABLE, "HTTP 503"), res(a, RV.REVIEWED)],
        "b": [res(b, RV.UNAVAILABLE, "HTTP 429")],
    }
    out, calls, _ = run([a, b], script, tmp_path)
    assert calls == ["a", "b", "a"] and out.answer.reviewer == "a"


def test_only_authors_family_answers_keeps_family_on_answerer(tmp_path):
    a, b = rev("a", "google"), rev("b", "anthropic")
    script = {"a": [res(a, RV.UNAVAILABLE, "HTTP 403")], "b": [res(b, RV.REVIEWED)]}
    out, _, _ = run([a, b], script, tmp_path)
    # independence is judged on the recorded answerer, so the evidence names ITS family
    assert out.evidence["answered_family"] == "anthropic" and out.answer.family == "anthropic"


def test_empty_diff_is_not_failed_over(tmp_path):
    a, b = rev("a"), rev("b")
    script = {"a": [res(a, RV.UNAVAILABLE, "the diff is empty — nothing was reviewed")], "b": []}
    out, calls, _ = run([a, b], script, tmp_path)
    assert calls == ["a"]
    assert out.evidence["answered_by"] == ""  # an empty diff reviewed nobody


def test_empty_chain_is_not_a_crash(tmp_path):
    out, calls, _ = run([], {}, tmp_path)
    assert calls == [] and out.evidence["answered_by"] == ""
    assert out.answer.status == RV.UNAVAILABLE


def test_malformed_cooldown_value_is_no_memory(tmp_path):
    store = RP.CoolDowns(tmp_path / "cd.json")
    store.mark("a", 999.0)
    (tmp_path / "cd.json").write_text('{"a": [300], "b": null}')
    # malformed -> no memory, no error: the mark is forgotten, treated as not cooling down
    assert store.left("a", 0.0) == 0.0


def test_ordering_name_lists_only():
    k, g, n, d = rev("kimi"), rev("gem"), rev("qwen"), rev("deep")
    allr = [d, n, g, k]
    # `priority_default` names the chain in ITS order; whatever a reviewer's `priority`
    # field says, a reviewer no name list places is `rest`.
    chain, rest = RP.order(allr, "critic", default=["gem", "kimi", "qwen"], gate_order={})
    assert [r.name for r in chain] == ["gem", "kimi", "qwen"] and [r.name for r in rest] == ["deep"]
    chain, rest = RP.order(allr, "critic", default=[], gate_order={"critic": ["qwen", "deep"]})
    assert [r.name for r in chain] == ["qwen", "deep"]
    assert {r.name for r in rest} == {"gem", "kimi"}
    chain, rest = RP.order([rev("p"), rev("q")], "critic", default=[], gate_order={})
    assert chain == [] and len(rest) == 2  # nothing named: run-all as before
    # A `priority` FIELD alone does not place a reviewer in the chain, so none forms here.
    chain, rest = RP.order([rev("o"), rev("z")], "critic", default=[], gate_order={})
    assert chain == [] and [r.name for r in rest] == ["o", "z"]


def test_parse_gate_order():
    assert RP.parse_gate_order(["critic=a, b", "bad", "x="]) == {"critic": ["a", "b"]}
