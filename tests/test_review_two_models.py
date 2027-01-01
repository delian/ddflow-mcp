"""B-one-model-reviews-both-gates: rubber_duck and critic of one item were done by one model in 192 of
330 items, and nothing said so. Operator (D-two-models-preferred): "In principle we prefer two models,
small changes could skip the two models and we insist but do not block for the high risk files"."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest
from conftest import run_cli
from helpers import git

from ddflow.api import review as api
from ddflow.api.review import failover as FO
from ddflow.api.review import second as S
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import review as RV
from ddflow.services import two_models as TM

KIMI, FLASH, GROK = "Kimi-K3.1-Pro", "deepseek-ai/DeepSeek-V4.1-Flash-1214", "grok-4.7"
AUTHOR = "claude-opus-5-6"


def _rev(name: str, model: str, **more):
    return RV.Reviewer(name=name, model=model, gates=["rubber_duck", "critic"], **more)


POOL = [_rev("kimi", KIMI), _rev("flash", FLASH), _rev("grok", GROK)]


def _rec(model: str, outcome: str = "passed", at: str = "2027-01-01T00:00:00Z", **ev):
    return NS(outcome=outcome, at=at, by=model, evidence={"reviewer": "r", "model": model, **ev})


def _item(**gates):
    return NS(id="T1", gates=gates)


def _second(it, gate: str = "critic", risky=(), pool=POOL, every=None):
    return S.second_for(Config(), it, gate, AUTHOR, pool, every or pool, lambda: list(risky))


def _names(revs):
    return [r.name for r in revs]


def test_the_second_gate_asks_another_model_first():
    got = _second(_item(rubber_duck=_rec(KIMI))).prefer(POOL)
    assert _names(got) == ["flash", "grok", "kimi"], "the same model stays, as the last resort"


def test_it_works_whichever_gate_comes_first():
    got = _second(_item(critic=_rec(FLASH)), gate="rubber_duck").prefer(POOL)
    assert _names(got) == ["kimi", "grok", "flash"]


def test_the_models_are_compared_not_the_reviewer_names():
    pool = [_rev("other-host", "moonshotai/Kimi-K3.1-Pro"), *POOL]
    got = _second(_item(rubber_duck=_rec(KIMI)), pool=pool).prefer(pool)
    assert _names(got) == ["flash", "grok", "other-host", "kimi"]


@pytest.mark.parametrize(
    "it, gate",
    [
        (None, "critic"),
        (_item(), "critic"),
        (_item(rubber_duck=_rec(KIMI, "unavailable")), "critic"),
        (_item(rubber_duck=_rec(KIMI)), "standards"),
    ],
)
def test_without_a_review_to_differ_from_the_order_stays(it, gate):
    got = _second(it, gate)
    assert got.prefer(POOL) == POOL and got.evidence([], {}) == {}


def test_a_redacted_model_is_found_through_its_reviewer():
    rec = _rec("[REDACTED:name]")
    rec.evidence["reviewer"] = "flash"
    assert _names(_second(_item(rubber_duck=rec)).prefer(POOL)) == ["kimi", "grok", "flash"]


def test_a_redacted_model_is_found_though_its_reviewer_does_not_serve_this_gate():
    rec = _rec("[REDACTED:name]")
    rec.evidence["reviewer"] = "duck-only"
    duck = RV.Reviewer(name="duck-only", model=KIMI, gates=["rubber_duck"])
    got = _second(_item(rubber_duck=rec), every=[duck, *POOL])
    assert _names(got.prefer(POOL)) == ["flash", "grok", "kimi"]


def test_independence_of_the_author_comes_before_a_second_model():
    """A model no map knows shows no independence: it is asked after the same, independent one."""
    pool = [_rev("unknown", "zzz-1"), _rev("kimi", KIMI)]
    assert _names(_second(_item(rubber_duck=_rec(KIMI)), pool=pool).prefer(pool)) == [
        "kimi",
        "unknown",
    ]


def test_the_record_that_judged_the_rule_is_read_also_at_the_same_second():
    why = {"two_models": {"met": False, "why": "flash: HTTP 503", "risky": []}}
    assert "flash: HTTP 503" in _status(_item(rubber_duck=_rec(KIMI), critic=_rec(KIMI, **why)))
    assert "flash: HTTP 503" in _status(_item(rubber_duck=_rec(KIMI, **why), critic=_rec(KIMI)))


def test_a_reviewer_that_cools_down_is_not_asked_and_is_named(tmp_path):
    second = _second(_item(rubber_duck=_rec(KIMI)))
    down = {"flash": RV.UNAVAILABLE}
    assert _run(second, down, ["kimi", "flash"], tmp_path)[0] == ["flash", "kimi"], (
        "how it is found out"
    )
    asked, results, ev = _run(second, down, ["kimi", "flash"], tmp_path)
    assert asked == ["kimi"]
    assert "flash: cooling down" in second.evidence(results, ev)["two_models"]["why"]


def _run(second, answers: dict[str, str], order: list[str], tmp_path):
    """The failover chain under an explicit gate order; ``answers``: reviewer -> status."""
    cfg = second.cfg
    cfg.review.gate_order = ["critic=" + ",".join(order)]
    cfg.review.failover_retries = 0
    asked, said, ev = [], [], {}

    def one(r):
        asked.append(r.name)
        status = answers.get(r.name, RV.REVIEWED)
        why = "" if status == RV.REVIEWED else "HTTP 503"
        return RV.ReviewResult(r.name, r.model, "", status=status, reason=why)

    results = [
        res
        for _r, res in FO.run_reviewers(
            POOL, "critic", cfg, tmp_path, one, said.append, ev, prefer=second.prefer
        )
    ]
    return asked, results, ev


def test_when_no_other_model_answers_the_same_one_may_do_both(tmp_path):
    second = _second(_item(rubber_duck=_rec(KIMI)))
    down = {"flash": RV.UNAVAILABLE}
    asked, results, ev = _run(second, down, ["kimi", "flash"], tmp_path)
    assert asked == ["flash", "kimi"] and results[0].reviewer == "kimi"
    got = second.evidence(results, ev)["two_models"]
    assert got["met"] is False and got["other_gate"] == "rubber_duck"
    assert "flash" in got["why"] and "503" in got["why"]


def test_an_explicit_order_is_a_limit_also_for_high_risk_files(tmp_path):
    """Who is left out of it may cost money or be kept for something else: never asked, but named."""
    second = _second(_item(rubber_duck=_rec(KIMI)), risky=["ddflow/hooks/guard.py"])
    asked, results, ev = _run(second, {}, ["kimi"], tmp_path)
    assert asked == ["kimi"]
    got = second.evidence(results, ev)["two_models"]
    assert got["met"] is False and got["risky"] == ["ddflow/hooks/guard.py"]
    assert "flash, grok" in got["why"] and "[review].gate_order" in got["why"]


def test_two_models_are_recorded_as_met(tmp_path):
    second = _second(_item(rubber_duck=_rec(KIMI)))
    _asked, results, ev = _run(second, {}, ["kimi", "flash"], tmp_path)
    got = second.evidence(results, ev)["two_models"]
    assert got["met"] is True and not got["why"]


def test_high_risk_files_with_one_model_are_warned_of_and_nothing_else(tmp_path):
    second = _second(_item(rubber_duck=_rec(KIMI)), risky=["a_guard.py"])
    _asked, results, ev = _run(second, {"flash": RV.UNAVAILABLE}, ["kimi", "flash"], tmp_path)
    warned = second.warning(results, ev)
    assert warned.startswith("WARNING: one model") and "a_guard.py" in warned
    calm = _second(_item(rubber_duck=_rec(KIMI)))
    assert not calm.warning(results, ev)


def _status(it):
    return " ".join(TM.two_model_notes(it))


def test_gate_status_names_the_models():
    two = _item(rubber_duck=_rec(FLASH), critic=_rec(KIMI))
    assert f"rubber_duck by {FLASH}, critic by {KIMI}" in _status(two)
    why = {"two_models": {"met": False, "why": "flash: HTTP 503", "risky": ["a_guard.py"]}}
    one = _item(rubber_duck=_rec(KIMI), critic=_rec(KIMI, at="2027-01-02T00:00:00Z", **why))
    said = _status(one)
    assert f"one model did both rubber_duck and critic: {KIMI}" in said
    assert "flash: HTTP 503" in said and "a_guard.py" in said


def test_a_combined_review_is_said_to_be_one():
    one = {"review_id": "R1"}
    it = _item(rubber_duck=_rec(KIMI, **one), critic=_rec(KIMI, **one))
    assert "one combined review" in _status(it)


def test_what_cannot_be_told_is_not_said():
    assert _status(_item(rubber_duck=_rec(KIMI))) == ""
    hidden = _item(rubber_duck=_rec("[REDACTED:name]"), critic=_rec("[REDACTED:name]"))
    assert "one model" not in _status(hidden) and "cannot be told" in _status(hidden)
    (said,) = TM.one_model_on_risk(hidden, ["a_guard.py"], Config().review.risk_globs)
    assert "cannot be told" in said


def test_the_closing_report_judges_the_final_files():
    """A high-risk file added after the reviews counts too."""
    it = _item(rubber_duck=_rec(KIMI), critic=_rec(KIMI))
    globs = Config().review.risk_globs
    (said,) = TM.one_model_on_risk(it, ["src/new_hook.py", "a.py"], globs)
    assert "src/new_hook.py" in said and "a.py," not in said and KIMI in said
    assert TM.one_model_on_risk(it, ["a.py"], globs) == []
    two = _item(rubber_duck=_rec(FLASH), critic=_rec(KIMI))
    assert TM.one_model_on_risk(two, ["src/new_hook.py"], globs) == []


def _review(repo, monkeypatch, gate: str, order: list[str], down: tuple[str, ...] = ()):
    """One real `review` of T1 with canned reviewers; (who was asked, the record, the text)."""
    asked = []

    def answer(r, *_a, **_k):
        asked.append(r.name)
        if r.name in down:
            return RV.ReviewResult(r.name, r.model, "", reason="HTTP 503")
        return RV.ReviewResult(r.name, r.model, "", status=RV.REVIEWED)

    monkeypatch.setattr(RV, "review", answer)
    monkeypatch.setattr(RV, "load_reviewers", lambda _repo: POOL)
    monkeypatch.setenv("DDFLOW_REVIEW_GATE_ORDER", json.dumps([f"{gate}={','.join(order)}"]))
    monkeypatch.setenv("DDFLOW_REVIEW_FAILOVER_RETRIES", "0")
    out = api.review(repo, item="T1", gate=gate, intent="change it", branch="review-me")
    rec = fold(EventLog(repo).read_all(), strict=False).items["T1"].gates[gate]
    return asked, rec, out.data.get("text") or out.reason


@pytest.mark.parametrize("name, warned", [("change.py", False), ("my_guard.py", True)])
def test_a_real_review_follows_the_rule_and_records_it(repo, log, monkeypatch, name, warned):
    log.append("task.added", "T1", {"title": "Review the change"})
    git(repo, "checkout", "-qb", "review-me")
    (repo / name).write_text("changed = True\n", encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-qm", "Change")
    asked, first, text = _review(repo, monkeypatch, "rubber_duck", ["kimi", "flash"])
    assert asked == ["kimi"], text
    assert "two_models" not in first.evidence
    asked, rec, text = _review(repo, monkeypatch, "critic", ["kimi", "flash"], down=("flash",))
    assert asked == ["flash", "kimi"] and rec.evidence["two_models"]["met"] is False
    assert rec.outcome == "passed", "warned of, never blocked"
    assert ("WARNING: one model did both rubber_duck and critic" in text) is warned, text


def test_gate_status_shows_the_line(repo, log):
    log.append("task.added", "T1", {"title": "t"})
    for gate, model in (("rubber_duck", FLASH), ("critic", KIMI)):
        ev = {"reviewer": "r", "model": model}
        log.append("gate.passed", "T1", {"gate": gate, "by": model, "evidence": ev})
    out = run_cli(repo, "gate", "status", "T1")[1]
    assert f"models: rubber_duck by {FLASH}, critic by {KIMI}" in out, out


def test_the_closing_report_of_an_item_says_it(repo, log):
    """Through `ddflow report`, with a high-risk file that came after both reviews."""
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "late_guard.py")
    assert run_cli(repo, "--agent", "a", "claim", "T1")[0] == 0
    for gate in ("rubber_duck", "critic"):
        ev = {"reviewer": "kimi", "model": KIMI}
        log.append("gate.passed", "T1", {"gate": gate, "by": KIMI, "evidence": ev})
    assert "no second model" not in run_cli(repo, "report", "T1")[1]
    tree = repo / ".ddflow" / "worktrees" / "T1"
    (tree / "late_guard.py").write_text("x = 1\n", encoding="utf-8")
    out = run_cli(repo, "report", "T1")[1]
    assert f"no second model: {KIMI} did both rubber_duck and critic" in out, out
    assert "late_guard.py" in out


def test_a_gate_that_nobody_reviewed_says_nothing_of_the_rule():
    """It is unavailable, which is no pass: there is no second review whose model could be judged."""
    second = _second(_item(rubber_duck=_rec(KIMI)), risky=["a_guard.py"])
    down = RV.ReviewResult("flash", FLASH, "", status=RV.UNAVAILABLE, reason="HTTP 503")
    assert second.evidence([down], {}) == {} and not second.warning([down], {})
    unavailable = _item(rubber_duck=_rec(KIMI), critic=_rec(KIMI, "unavailable"))
    assert _status(unavailable) == ""
