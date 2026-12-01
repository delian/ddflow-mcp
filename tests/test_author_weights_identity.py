"""The author's own weights are never an independent reviewer, however the id is spelled:
quantisation suffix, server tag, repository prefix or naming style (bug Be9fa929058,
D-reviewer-independence-soft)."""

import pytest
from test_gates import item

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.services import gates as G
from ddflow.services.gates import reviewers as GR

SAME = [
    # the two pairs reproduced in the bug
    ("qwen3-32b", "qwen3-32b-q4_k_m"),
    ("qwen3:32b", "Qwen/Qwen3-32B"),
    # quantisation and file format
    ("qwen3:32b", "qwen3:32b-q8_0"),
    ("qwen3-32b", "Qwen3-32B-AWQ"),
    ("qwen3-32b", "qwen3-32b-GPTQ-4bit"),
    ("qwen3-32b", "qwen3-32b.IQ4_XS.gguf"),
    ("qwen3-32b", "qwen3-32b-IQ1_S.gguf"),
    ("qwen3-32b", "qwen3-32b-IQ1_M.gguf"),
    ("qwen3-32b", "qwen3-32b-TQ1_0.gguf"),
    ("qwen3-32b", "qwen3-32b-TQ2_0.gguf"),
    ("qwen3-32b", "qwen3-32b@q4_k_m"),
    ("Qwen3.8-Flash-Next", "Qwen/Qwen3.8-Flash-Next-FP8"),
    ("qwen3:32b", "hf.co/bartowski/Qwen_Qwen3-32B-GGUF:Q4_K_M"),
    # server tags and prefixes
    ("deepseek-ai/DeepSeek-V4.1-Flash", "deepseek-v4.1-flash:latest"),
    ("gpt-oss:120b", "gpt-oss:120b-cloud"),
    ("qwen3:32b", "ollama:qwen3:32b"),
    ("qwen3:32b", "acme:qwen3:32b"),
    ("qwen3:32b", "acme2:qwen3:32b"),
    ("qwen3-32b", "acme:qwen3-32b"),
    ("mixtral-8x7b", "acme:mixtral-8x7b"),
    ("acme:qwen3-32b", "acme2:qwen3-32b"),
    ("qwen3:32b-q4_k_m", "acme:qwen3:32b-q4_k_m"),
    ("qwen3:32b-instruct", "acme2:qwen3:32b-instruct"),
    ("gpt-5:latest", "acme:gpt-5:latest"),
    ("gpt-5:latest", "acme2:gpt-5:latest"),
    ("qwen3:latest", "qwen3:8b"),  # the tag hides the size: not shown to differ
    # naming style
    ("llama3.1:8b", "meta-llama/Meta-Llama-3.1-8B-Instruct"),
    ("gemma3:27b", "google/gemma-3-27b-it"),
    ("claude-opus-5-5", "claude-opus-5.5"),
    ("claude-sonnet-5-5", "claude-sonnet-5-5[1m]"),
    ("claude-sonnet-4-5", "claude-sonnet-4-5-20250929"),
    ("claude-sonnet-4-5", "claude-sonnet-4-5@20250929"),
    ("claude-sonnet-4-5", "us.anthropic.claude-sonnet-4-5-20250929-v1:0"),
    ("qwen3-32b", "us.custom.qwen3-32b-v1:0"),
    ("mai-code-2-flash", "MAI Code 2 Flash"),
    ("ai21.jamba-1-5-mini-v1:0", "jamba-1.5-mini"),
    ("ai21.j2-ultra-v1", "j2-ultra"),
    ("us.ai21.j2-ultra-v1", "j2-ultra"),
    ("bedrock:ai21.j2-ultra-v1", "j2-ultra"),
]

DIFFERENT = [
    ("deepseek-v2", "deepseek-v3"),
    ("qwen3-32b", "qwen3-14b"),
    ("qwen3:32b", "qwen3:8b"),
    ("acme:qwen3-32b", "acme2:qwen3-8b"),
    ("qwen3:reasoning", "llama3:reasoning"),
    ("qwen3:reasoning-32b", "llama3:reasoning-32b"),
    ("qwen3-32b", "qwen2.5-32b"),
    ("qwen3-32b", "qwen3-coder-32b"),
    ("claude-opus-5-5", "claude-sonnet-5-5"),
    ("claude-opus-5-5", "claude-opus-5"),
    ("claude-opus-5", "claude-opus-4"),
    ("claude-3-5-sonnet-20240620", "claude-3-5-sonnet-20241022"),
    ("deepseek-v4.1-flash", "deepseek-v4-pro"),
    ("gpt-5", "gpt-5-mini"),
    ("phi-4", "phi-4-mini"),
    ("mixtral-8x7b", "mixtral-8x22b"),
    ("llama3.1:8b", "llama3.2:8b"),
]


@pytest.mark.parametrize("author,reviewer", SAME)
def test_a_variant_of_the_authors_weights_never_counts(author, reviewer):
    cfg = Config()
    for a, r in ((author, reviewer), (reviewer, author)):
        assert GR.is_author_model(r, a)
        assert GR.review_tier(cfg, a, r) == "none"


@pytest.mark.parametrize("author,reviewer", DIFFERENT)
def test_another_size_generation_or_tier_stays_a_different_model(author, reviewer):
    assert not GR.is_author_model(reviewer, author)


def test_a_sibling_model_still_reaches_tier_model():
    assert GR.review_tier(Config(), "qwen3-32b", "qwen3-14b-q4_k_m") == "model"


@pytest.mark.parametrize("a,b", [("", ""), ("", "qwen3"), ("latest", "q4_k_m")])
def test_nothing_is_shared_by_ids_that_name_no_model(a, b):
    assert not GR.is_author_model(a, b)


def test_complete_refuses_a_quantised_copy_of_the_author(repo, log, cfg):
    gd = G.load_gates(repo, cfg)
    item(log)
    G.record(log, cfg, "T1", "critic", "passed", evidence={"model": "qwen3-32b-q4_k_m"}, gates=gd)
    state = fold(log.read_all())
    assert GR.independence_tier(state, cfg, "T1", "Qwen/Qwen3-32B")[0] == "none"
