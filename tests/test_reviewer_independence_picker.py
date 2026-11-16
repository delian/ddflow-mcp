"""The reviewer picker order (DX-reviewer-independence-picker): another family first,
then the farthest model of the author's family, and the author's own model never offered.
These are the tests that follow `prefer_independent` out of ``test_reviewer_independence_soft``."""

from types import SimpleNamespace

from ddflow.api.review.tier import _distance, prefer_independent
from ddflow.services.gates import reviewers as GR


def _mk(cfg):
    def build(m):
        return SimpleNamespace(model=m, resolved_family=lambda m=m: GR.family_of(m, cfg))

    return build


def _state(model: str):
    return SimpleNamespace(sessions={0: SimpleNamespace(agent="a", model=model, started_at=1)})


def test_the_picker_prefers_another_family_then_the_farthest_model(cfg):
    cfg.agent.family = ""
    mk = _mk(cfg)
    st = _state("claude-opus-5")
    revs = [
        mk("claude-opus-5"),
        mk("claude-sonnet-4-5"),
        mk("claude-haiku-3"),
        mk("gemini-2.5-pro"),
    ]
    got = [r.model for r in prefer_independent(st, cfg, "a", revs)]
    assert got[0] == "gemini-2.5-pro" and "claude-opus-5" not in got
    # size/generation distance: haiku-3 shares fewer name parts with opus-5 than sonnet-4-5
    assert got.index("claude-haiku-3") < got.index("claude-sonnet-4-5")


def test_the_picker_never_offers_the_authors_own_model_even_prefixed(cfg):
    cfg.agent.family = ""
    mk = _mk(cfg)
    st = _state("anthropic/claude-opus-5")
    assert prefer_independent(st, cfg, "a", [mk("claude-opus-5")]) == []


def test_a_different_generation_ranks_farther_than_a_different_tier():
    assert _distance("claude-sonnet-3", "claude-sonnet-5") > _distance(
        "claude-sonnet-3", "claude-haiku-3"
    )
