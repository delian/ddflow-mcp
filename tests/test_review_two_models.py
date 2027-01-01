"""B-one-model-reviews-both-gates: rubber_duck and critic of one item were done by one model in 192 of
330 items, and nothing said so. Operator (D-two-models-preferred): "In principle we prefer two models,
small changes could skip the two models and we insist but do not block for the high risk files"."""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from ddflow.api.review import failover as FO
from ddflow.api.review import second as S
from ddflow.config import Config
from ddflow.services import review as RV
from ddflow.services.gates import review_author as RA
from ddflow.services.gates import reviewers as GR

KIMI, FLASH, GROK = "Kimi-K3.1-Pro", "deepseek-ai/DeepSeek-V4.1-Flash-1214", "grok-4.7"
AUTHOR = "claude-opus-5-6"


def _rev(name: str, model: str, **more):
    return RV.Reviewer(name=name, model=model, gates=["rubber_duck", "critic"], **more)


POOL = [_rev("kimi", KIMI), _rev("flash", FLASH), _rev("grok", GROK)]


def _rec(model: str, outcome: str = "passed", at: str = "2027-01-01T00:00:00Z", **ev):
    return NS(outcome=outcome, at=at, by=model, evidence={"reviewer": "r", "model": model, **ev})


def _item(**gates):
    return NS(id="T1", gates=gates)


def _second(it, gate: str = "critic", risky=(), pool=POOL):
    return S.second_for(Config(), it, gate, AUTHOR, pool, lambda: list(risky))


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
    return " ".join(RA.two_model_notes(it))


def test_gate_status_names_the_models():
    two = _item(rubber_duck=_rec(FLASH), critic=_rec(KIMI))
    assert f"rubber_duck by {FLASH}, critic by {KIMI}" in _status(two)
    assert _status(two) in " ".join(GR.tier_notes(two))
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
    assert "one model" not in _status(hidden)


def test_the_closing_report_judges_the_final_files():
    """A high-risk file added after the reviews counts too."""
    it = _item(rubber_duck=_rec(KIMI), critic=_rec(KIMI))
    globs = Config().review.risk_globs
    (said,) = RA.one_model_on_risk(it, ["src/new_hook.py", "a.py"], globs)
    assert "src/new_hook.py" in said and "a.py," not in said and KIMI in said
    assert RA.one_model_on_risk(it, ["a.py"], globs) == []
    two = _item(rubber_duck=_rec(FLASH), critic=_rec(KIMI))
    assert RA.one_model_on_risk(two, ["src/new_hook.py"], globs) == []
