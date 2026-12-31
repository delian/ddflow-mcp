"""An empty answer says why, as far as the server tells (B6fb5a535d6).

"empty completion" was all the record held, so nobody could say whether a model ran out of tokens, was
stopped, or a cache repeated an old nothing. No text of the reply and no key is kept."""

from __future__ import annotations

import json

import pytest

from ddflow.adapters.fakes.http import FakeHttpClient
from ddflow.adapters.reviewer_clients import EMPTY, empty_reason
from ddflow.services import review as RV

CLEAN = "STATUS: NO FINDINGS"
DIFF = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a = 1\n+a = 2\n"
SECRET = "sk-secret-thought"


def _openai(content: str | None = "", finish: str = "stop", **message) -> dict:
    usage = {"prompt_tokens": 2345, "completion_tokens": 7,
             "completion_tokens_details": {"reasoning_tokens": 5},
             "prompt_tokens_details": {"cached_tokens": 2300}}  # fmt: skip
    choice = {"message": {"content": content, **message}, "finish_reason": finish}
    return {"id": "r1", "choices": [choice], "usage": usage}


@pytest.mark.parametrize(
    ("body", "said"),
    [
        (
            _openai(reasoning_content=SECRET),
            "finish reason stop; tokens: prompt 2345, completion 7, reasoning 5, cached 2300; "
            "reasoning without an answer",
        ),
        (
            {"stop_reason": "end_turn", "content": [{"type": "thinking", "thinking": SECRET}],
             "usage": {"input_tokens": 10, "output_tokens": 0, "cache_read_input_tokens": 0}},
            "finish reason end_turn; tokens: prompt 10, completion 0, reasoning not given, cached 0; "
            "reasoning without an answer",
        ),
        (
            {"candidates": [{"finishReason": "SAFETY", "content": {"parts": []}}],
             "usageMetadata": {"promptTokenCount": 9, "thoughtsTokenCount": 3}},
            "finish reason SAFETY; tokens: prompt 9, completion not given, reasoning 3, "
            "cached not given; no reasoning text",
        ),
        (
            {"choices": [{"message": {"content": ""}}]},
            "finish reason not given; tokens: prompt not given, completion not given, "
            "reasoning not given, cached not given; no reasoning text",
        ),
    ],
    ids=["openai", "anthropic", "gemini", "a server that tells nothing"],
)  # fmt: skip
def test_the_reason_holds_what_the_server_tells(body, said):
    assert empty_reason(body, 3.14159) == f"{EMPTY}: {said}; 3.1 s"
    assert SECRET not in empty_reason(body, 1.0)


def test_only_numbers_and_a_word_are_taken_from_the_server():
    body = _openai(finish=f"{SECRET} \n" * 9)
    body["usage"]["prompt_tokens"] = SECRET
    said = empty_reason(body, 1.0)
    assert "prompt not given" in said and "\n" not in said and len(said) < 260


def test_the_word_of_a_cache_is_kept():
    assert empty_reason(_openai(), 0.0, "x-cache HIT").endswith(
        "0.0 s; the gateway says: x-cache HIT"
    )


@pytest.fixture
def server(monkeypatch):
    """The reviewer's server, played by the fake HTTP client: one reply after another."""

    def serve(*replies: tuple[dict, dict]) -> FakeHttpClient:
        client = FakeHttpClient()
        for body, headers in replies:
            client.when(body=json.dumps(body), headers=headers, once=True)
        monkeypatch.setattr(RV, "_client", lambda: client)
        return client

    return serve


def _review() -> RV.ReviewResult:
    rev = RV.Reviewer(name="r", base_url="http://unused/v1", model="m", hedge=1)
    return RV.review(rev, DIFF, "the intent")


def test_an_answer_that_stays_empty_leaves_its_reason_on_the_record(server):
    server((_openai(), {"X-Cache": "HIT", "X-Cache-Key": SECRET}), (_openai(), {}))
    res = _review()
    assert res.status == RV.UNAVAILABLE and res.chunks_off_contract == 1
    [lost] = res.unreviewed
    assert lost["reason"].startswith(f"{EMPTY}: finish reason stop; tokens: prompt 2345")
    first, second = res.origin["empties"]
    assert "the gateway says: x-cache HIT" in first and "gateway" not in second
    assert SECRET not in json.dumps(res.evidence()) + json.dumps(res.origin)


def test_an_empty_answer_that_a_retry_made_good_is_kept_too(server):
    server((_openai(), {}), (_openai(CLEAN), {}))
    res = _review()
    assert res.status == RV.REVIEWED
    [empty] = res.origin["empties"]
    assert empty.startswith(EMPTY)


def test_a_review_without_an_empty_answer_has_no_such_list(server):
    server((_openai(CLEAN), {}))
    assert "empties" not in _review().origin
