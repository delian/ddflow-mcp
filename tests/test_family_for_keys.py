"""Model-family key matching and ambiguity, including B7f815b7d88 and B2c3b3aefc4.

`family_for` lower-cased the model but not the key, so `families = {Claude = "anthropic"}`
never matched `claude-3-5-sonnet` and the operator's entry was silently ignored; and an
empty key matched every model, so one stray `"" = "openai"` made every reviewer OpenAI.
Family and router hints both compare case-insensitively and ignore empty keys.
Family hints also respect token boundaries and require a single lineage.
"""

from __future__ import annotations

import pytest

from ddflow.config import Config, family_for, router_set
from ddflow.config_sections.agent import FAMILY_HINTS
from ddflow.services.gates.reviewers import review_tier


def test_a_capitalised_key_matches_case_blind():
    assert family_for("claude-3-5-sonnet", {"Claude": "anthropic"}) == "anthropic"
    assert family_for("Claude-3-5-Sonnet", {"CLAUDE": "anthropic"}) == "anthropic"


def test_an_empty_key_matches_nothing():
    assert family_for("qwen2.5", {"": "openai"}) == ""
    assert family_for("qwen2.5", {"": "openai", "qwen": "alibaba"}) == "alibaba"


def test_the_shipped_hints_each_match_a_delimited_token():
    for needle, fam in FAMILY_HINTS.items():
        assert family_for(f"x-{needle}-y", {needle: fam}) == fam


def test_families_and_routers_agree_on_the_match():
    assert router_set("My-HydraFusion", {"HydraFusion": ["openai"]}) == ["openai"]
    assert family_for("My-HydraFusion", {"HydraFusion": "openai"}) == "openai"


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("dolphin3:8b", ""),
        ("example/alphacodexx", ""),
        ("example/phiword", ""),
        ("o10", ""),
        ("SmolLM20", ""),
        ("deepseek-r1-distill-llama", ""),
        ("llama-deepseek-r1-distill", ""),
        ("owner/phi3-mini", "microsoft"),
        ("owner/Qwen2.5-Coder", "alibaba"),
        ("gpt-5.6-codex", "openai"),
        ("devstral-small-2505", "mistral"),
        ("magistral-medium-latest", "mistral"),
        ("HuggingFaceTB/SmolLM2-135M-Instruct", "huggingface"),
    ],
)
def test_family_inference_requires_a_single_lineage_at_token_boundaries(model, expected):
    assert family_for(model) == expected


def test_ambiguous_configured_hints_are_order_invariant():
    hints = {"custom": "lineage-one", "version": "lineage-two"}
    assert family_for("Custom-Version2", hints) == ""
    assert family_for("Custom-Version2", dict(reversed(hints.items()))) == ""


@pytest.mark.parametrize("reviewer", ["EleutherAI/gpt-j-6b", "gpt-neo-2.7b", "gpt-neox-20b"])
def test_eleutherai_gpt_names_do_not_establish_openai_independence(reviewer):
    cfg = Config()
    assert family_for(reviewer, cfg.agent.families) == ""
    assert family_for("pythia-6.9b", cfg.agent.families) == "eleutherai"
    assert review_tier(cfg, "pythia-6.9b", reviewer) == "none"
    assert family_for("gpt-4o") == "openai"
