"""An empty answer is asked for again in the same run, by a request no cache has seen (B58dbd5cedf).

The gateway in front of a reviewer seems to answer a repeated request from its cache, an empty answer
too. A small server here does the same: it keeps every answer by the whole request."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ddflow.services import review as RV

CLEAN = "STATUS: NO FINDINGS"
DIFF = "".join(
    f"diff --git a/{f}.py b/{f}.py\n--- a/{f}.py\n+++ b/{f}.py\n@@ -1 +1 @@\n-old_{f} = 1\n+new_{f} = 2\n"
    for f in ("one", "two")
)


class Gateway(ThreadingHTTPServer):
    """Answers with ``reply(user prompt)`` and keeps it for the same request."""

    def __init__(self, reply: Callable[[str], str]) -> None:
        self.reply, self.asked, self.cache = reply, [], {}
        self.guard = threading.Lock()
        super().__init__(("127.0.0.1", 0), _Handler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/v1"


class _Handler(BaseHTTPRequestHandler):
    server: Gateway

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers["Content-Length"])).decode()
        user = json.loads(raw)["messages"][1]["content"]
        with self.server.guard:
            self.server.asked.append(user)
            text = self.server.cache.setdefault(raw, self.server.reply(user))
        body = json.dumps({"choices": [{"message": {"content": text}, "finish_reason": "stop"}]})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *_a) -> None:
        pass


@pytest.fixture
def gateway():
    started = []

    def start(reply: Callable[[str], str]) -> Gateway:
        server = Gateway(reply)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        started.append(server)
        return server

    yield start
    for server in started:
        server.shutdown()
        server.server_close()


def _review(server: Gateway, diff: str = DIFF, **kw) -> RV.ReviewResult:
    size = max(len(x) for x in diff.split("diff --git")) + 20  # one file to a chunk
    rev = RV.Reviewer(
        name="r", base_url=server.url, model="m", max_chunk_chars=size, timeout_s=30, hedge=1
    )
    return RV.review(rev, diff, "the intent", **kw)


def _first_time_empty() -> Callable[[str], str]:
    """Empty for the first request about ``one``, a review for any other request."""
    seen = []

    def reply(user: str) -> str:
        if "new_one" in user and not seen:
            seen.append(user)
            return ""
        return CLEAN

    return reply


def test_a_chunk_that_came_back_empty_is_asked_again_and_reviewed(gateway):
    server = gateway(_first_time_empty())
    res = _review(server)
    assert res.status == RV.REVIEWED, (res.reason, res.unreviewed)
    assert (res.chunks_reviewed, res.chunks_total, res.unreviewed) == (2, 2, [])
    assert len(server.asked) == 3, "the empty chunk once more, the other only once"


def test_the_second_request_differs_only_by_a_line_that_asks_for_nothing(gateway):
    server = gateway(_first_time_empty())
    _review(server)
    first, again = (u for u in server.asked if "new_one" in u)
    assert again.startswith(first.rstrip()), "the question itself is word for word the same"
    (line,) = again[len(first.rstrip()) :].strip().splitlines()
    assert "retry 1" in line and "changes nothing" in line


def test_a_later_run_that_meets_the_cached_empty_answer_gets_a_new_one(gateway):
    """What happened on 2026-12-31: three runs, three times the same cached nothing."""
    server = gateway(lambda user: CLEAN if "retry" in user or "new_two" in user else "")
    one, two = _review(server), _review(server)
    assert one.status == two.status == RV.REVIEWED
    marks = [u.strip().splitlines()[-1] for u in server.asked if "retry 1" in u]
    assert len(marks) == 2 and marks[0] != marks[1], "a cache may know the first retry by now"


def test_an_answer_that_stays_empty_stays_partial_and_the_asking_ends(gateway):
    server = gateway(lambda user: "" if "new_one" in user else CLEAN)
    res = _review(server)
    assert res.status == RV.PARTIAL and res.chunks_reviewed == 1
    [lost] = res.unreviewed
    assert lost["reason"].startswith("empty completion: finish reason stop")
    assert len(server.asked) == 4, "first, and twice more for the one chunk"


def test_a_reviewer_that_answers_nothing_at_all_is_asked_once_more_only(gateway):
    server = gateway(lambda _user: "")
    res = _review(server)
    assert res.status == RV.UNAVAILABLE and res.chunks_reviewed == 0
    assert len(server.asked) == 4, "two chunks, twice"


def test_only_the_chunk_that_was_asked_for_is_asked_again(gateway):
    server = gateway(_first_time_empty())
    res = _review(server, only=[1])
    assert res.reviewed == [1] and len(server.asked) == 2
    assert all("new_two" not in u.partition("```diff")[2] for u in server.asked)


def test_a_review_without_an_empty_answer_sends_nothing_more(gateway):
    server = gateway(lambda _user: CLEAN)
    assert _review(server).status == RV.REVIEWED and len(server.asked) == 2


def _raced(monkeypatch, *rounds: list[tuple[str, str]]) -> list[list[str]]:
    """Each race of a review answers with the next of ``rounds``; returns what each was asked."""
    asked: list[list[str]] = []
    left = list(rounds)

    def race(_rev, _system, users, _started, *, on_tick=None, **_kw):
        asked.append(users)
        if on_tick:
            on_tick(list(range(len(users))))
        return left.pop(0) if left else [(CLEAN, "")] * len(users)

    monkeypatch.setattr(RV, "_race", race)
    return asked


def _reviewed(**kw) -> RV.ReviewResult:
    size = max(len(x) for x in DIFF.split("diff --git")) + 20
    rev = RV.Reviewer(name="r", base_url="http://unused/v1", model="m", max_chunk_chars=size)
    monkey = kw.pop("monkeypatch")
    monkey.setattr("ddflow.services.review.runner._preflight", lambda *_a, **_kw: None)
    return RV.review(rev, DIFF, "the intent", **kw)


def test_a_retry_that_ends_in_an_error_says_which(monkeypatch):
    asked = _raced(monkeypatch, [("", ""), (CLEAN, "")], [("", "HTTP 503: no backend")])
    res = _reviewed(monkeypatch=monkeypatch)
    assert res.status == RV.PARTIAL and len(asked) == 2
    assert [u["reason"] for u in res.unreviewed] == ["HTTP 503: no backend"]


def test_a_retry_that_ran_out_of_tokens_is_halved_as_any_other(monkeypatch):
    diff = DIFF.replace("+new_one = 2\n", "+new_one = 2\n@@ -9 +9 @@\n-old_far = 1\n+new_far = 2\n")
    size = max(len(x) for x in diff.split("diff --git")) + 20
    monkeypatch.setattr("ddflow.services.review.runner._preflight", lambda *_a, **_kw: None)
    asked = _raced(
        monkeypatch,
        [("", ""), (CLEAN, "")],
        [("", f"{RV.TRUNCATED} all tokens gone")],
    )
    rev = RV.Reviewer(name="r", base_url="http://unused/v1", model="m", max_chunk_chars=size)
    res = RV.review(rev, diff, "the intent")
    assert res.status == RV.REVIEWED, res.reason
    assert [len(users) for users in asked[:2]] == [2, 1], "whole, then the one with its mark"
    assert len(asked) == 3 and len(asked[2]) > 1, "then in parts"


def test_the_progress_names_only_the_chunks_that_are_asked_again(monkeypatch):
    said: list[str] = []
    three = DIFF + DIFF.split("diff --git")[1].replace("one", "six").join(["diff --git", ""])
    size = max(len(x) for x in three.split("diff --git")) + 20
    monkeypatch.setattr("ddflow.services.review.runner._preflight", lambda *_a, **_kw: None)
    _raced(
        monkeypatch,
        [("", ""), (CLEAN, ""), ("", "")],
        [(CLEAN, ""), ("", "")],
        [(CLEAN, "")],
    )
    rev = RV.Reviewer(name="r", base_url="http://unused/v1", model="m", max_chunk_chars=size)
    res = RV.review(rev, three, "the intent", on_progress=said.append)
    assert res.status == RV.REVIEWED, res.reason
    ticks = [x for x in said if "waiting on" in x and "retry" in x]
    assert len(ticks) == 2 and "(1, 3)" in ticks[0] and "(3)" in ticks[1], said
