"""Two gates are two reviews: each is asked its own question, and one answer never stands for both
unnoticed (Bf9a9fe4848). One combined review may still count for both gates of a small change, but not
of a high-risk file (operator, Q168f14431a).

`rubber_duck` and `critic`, run one by one, sent the same prompt. An endpoint that caches its
replies then answered the critic in 0.2 s with the rubber_duck's own reply, and critic was recorded
passed. Measured on that endpoint: the second of two equal requests came back in 0.08 s with the id
and the creation time of the first.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git as _git

import ddflow.api.review as api
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import review as RV

CLEAN = "STATUS: NO FINDINGS"
PAIR = "rubber_duck,critic"


class CachingReviewer:
    """An OpenAI-compatible reviewer that answers an equal request from its cache."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.cache: dict[str, dict] = {}
        self.reply = CLEAN

    def __call__(self, url, payload, headers, timeout_s):
        self.prompts.append("\n".join(m["content"] for m in payload["messages"]))
        key = json.dumps(payload, sort_keys=True)
        if key not in self.cache:
            n = len(self.cache) + 1
            message = {"role": "assistant", "content": self.reply}
            choice = {"index": 0, "message": message, "finish_reason": "stop"}
            self.cache[key] = {"id": f"chatcmpl-{n}", "created": 1000 + n, "choices": [choice]}
        return self.cache[key], ""


@pytest.fixture
def endpoint(monkeypatch) -> CachingReviewer:
    fake = CachingReviewer()
    monkeypatch.setattr(RV, "_post_json", fake)
    return fake


def _reviewer(name: str, gates: str) -> str:
    return (
        f'[[reviewer]]\nname = "{name}"\nkind = "openai"\nbase_url = "https://example.invalid/v1"\n'
        f'model = "gemini-2.5-pro"\nhedge = 1\ngates = [{gates}]\n'
    )


def _setup(repo: Path, extra: str = "", gates: str = '"critic", "rubber_duck"') -> None:
    """One reviewer for both gates, never combined unless ``extra`` says so."""
    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text(
        "[worktree]\nenabled = false\n"
        + _reviewer("fake", gates)
        + (extra or "[review]\ncombined_under_lines = 0\n")
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "add files", "--globs", "*.py")
    _git(repo, "checkout", "-q", "-b", "feat")
    (repo / "x.py").write_text("x = 1\n")
    _git(repo, "add", "x.py")
    _git(repo, "commit", "-qm", "work")


def _gates(repo: Path) -> dict:
    return fold(EventLog(repo).read_all(), strict=False).items["T1"].gates


def _same_question(monkeypatch) -> None:
    """The fault itself: a project whose prompt does not carry the gate's instructions."""
    from ddflow.api.review import run

    monkeypatch.setattr(run.LENS, "asked", lambda intent, *_a: intent)


@pytest.mark.parametrize(
    "calls", [[PAIR], ["rubber_duck", "critic"]], ids=["one-call", "two-calls"]
)
def test_each_gate_is_asked_its_own_question(repo, endpoint, calls):
    _setup(repo)
    for gate in calls:
        api.review(repo, gate=gate, item="T1", branch="feat")

    duck, critic = endpoint.prompts
    assert duck != critic
    assert "walk through the change" in duck and "rubber_duck gate" in duck
    assert "try to refute the change" in critic and "critic gate" in critic
    gates = _gates(repo)
    assert gates["rubber_duck"].outcome == gates["critic"].outcome == "passed"
    said = [gates[g].evidence["review_sources"][0] for g in ("rubber_duck", "critic")]
    assert said[0]["questions"] and said[0]["questions"] != said[1]["questions"]
    assert said[0]["replies"] == ["fake:chatcmpl-1@1001"] and said[1]["replies"] == [
        "fake:chatcmpl-2@1002"
    ]


def test_the_callers_own_intent_keeps_the_gates_question(repo, endpoint):
    _setup(repo)
    api.review(repo, gate=PAIR, item="T1", branch="feat", intent="add x to the module")
    duck, critic = endpoint.prompts
    assert "add x to the module" in duck and "add x to the module" in critic
    assert duck != critic


def test_a_gate_without_a_lens_is_named_in_its_prompt(repo, endpoint):
    _setup(repo, gates='"critic", "arbiter"')
    api.review(repo, gate="critic,arbiter", item="T1", branch="feat")
    assert "arbiter gate" in endpoint.prompts[1] and "arbiter gate" not in endpoint.prompts[0]


def test_a_reply_the_other_gate_already_got_is_no_second_review(repo, endpoint, monkeypatch):
    _setup(repo)
    _same_question(monkeypatch)

    out = api.review(repo, gate=PAIR, item="T1", branch="feat")

    gates = _gates(repo)
    assert gates["rubber_duck"].outcome == "passed"
    assert gates["critic"].outcome == "unavailable", gates["critic"].evidence
    assert "rubber_duck" in gates["critic"].reason, gates["critic"].reason
    assert out.exit != 0


def test_the_same_question_to_a_reviewer_without_reply_ids_is_no_second_review(
    repo, endpoint, monkeypatch
):
    """A command, or a server that sends no id: the equal prompt is what shows it."""
    _setup(repo)
    _same_question(monkeypatch)

    def without_id(*args):
        body, err = endpoint(*args)
        return {"choices": body["choices"]}, err

    monkeypatch.setattr(RV, "_post_json", without_id)
    api.review(repo, gate=PAIR, item="T1", branch="feat")
    assert _gates(repo)["critic"].outcome == "unavailable"


def test_two_servers_that_hand_out_the_same_id_gave_two_replies(repo, endpoint, monkeypatch):
    """An id is its server's own, so an equal one from another server, with the same model too, is
    another reply (roborev 8004, 8008)."""
    order = (
        '[review]\ncombined_under_lines = 0\ngate_order = ["rubber_duck=fake", "critic=other"]\n'
    )
    other = _reviewer("other", '"critic"').replace("example.invalid", "second.invalid")
    _setup(repo, order + other)

    def always_one(*args):
        body, err = endpoint(*args)
        return {"id": "chatcmpl-1", "choices": body["choices"]}, err

    monkeypatch.setattr(RV, "_post_json", always_one)
    api.review(repo, gate=PAIR, item="T1", branch="feat")
    gates = _gates(repo)
    assert gates["rubber_duck"].outcome == gates["critic"].outcome == "passed", gates[
        "critic"
    ].reason


@pytest.mark.parametrize("again", [False, True], ids=["once", "after-a-chunk-re-run"])
def test_one_chunk_the_other_gate_already_asked_is_no_review_of_it(
    repo, endpoint, monkeypatch, again
):
    """A re-run of one chunk repeats one question of the other gate's longer review (roborev 8000).
    Every recorded round counts, not only the other gate's last one (roborev 8006)."""
    small = _reviewer("fake", '"critic", "rubber_duck"') + "max_chunk_chars = 1200\n"
    _setup(repo)
    config = repo / ".ddflow" / "config.toml"
    config.write_text("[worktree]\nenabled = false\n[review]\ncombined_under_lines = 0\n" + small)
    for name in ("y.py", "z.py"):
        (repo / name).write_text("".join(f"v{n} = {n}  # a line of {name}\n" for n in range(40)))
    _git(repo, "add", "y.py", "z.py")
    _git(repo, "commit", "-qm", "more work")

    def without_id(*args):
        body, err = endpoint(*args)
        return {"choices": body["choices"]}, err

    monkeypatch.setattr(RV, "_post_json", without_id)
    api.review(repo, gate="critic", item="T1", branch="feat")
    assert _gates(repo)["critic"].evidence["chunks_total"] > 1, "not the case this test is about"
    _same_question(monkeypatch)
    api.review(repo, gate="rubber_duck", item="T1", branch="feat")
    if again:
        api.review(repo, gate="rubber_duck", item="T1", branch="feat", chunks=[1])
        (kept,) = _gates(repo)["rubber_duck"].evidence["review_sources"]
        assert len(kept["questions"]) == 1, "the last record holds the re-run chunk's exchange only"
    before = _gates(repo)["critic"]

    out = api.review(repo, gate="critic", item="T1", branch="feat", chunks=[2 if again else 1])

    assert out.exit == 3 and "no second review for critic" in out.reason, out.reason
    assert _gates(repo)["critic"].at == before.at, "the record it would have merged into changed"


def test_a_record_that_cannot_be_read_back_is_not_taken_for_none(repo, endpoint):
    """Whether the other gate got this answer cannot be told, so it is no second review."""
    _setup(repo)
    config = repo / ".ddflow" / "config.toml"
    config.write_text(
        config.read_text() + "[log]\nevidence_blobs = true\nevidence_blob_min_bytes = 1\n"
        'evidence_blob_keys = ["review_sources"]\n'
    )
    api.review(repo, gate="rubber_duck", item="T1", branch="feat")
    blobs = [p for p in (repo / ".ddflow" / "blobs").rglob("*") if p.is_file()]
    assert blobs, "not the case this test is about"
    for blob in blobs:
        blob.unlink()
    api.review(repo, gate="critic", item="T1", branch="feat")
    critic = _gates(repo)["critic"]
    assert critic.outcome == "unavailable" and "cannot be told" in critic.reason, critic.reason


def test_another_reviewer_is_asked_when_the_first_only_repeats_itself(repo, endpoint, monkeypatch):
    order = '[review]\ncombined_under_lines = 0\npriority_default = ["fake", "other"]\n'
    other = _reviewer("other", '"critic", "rubber_duck"').replace("gemini-2.5-pro", "gemini-3")
    _setup(repo, order + other)
    _same_question(monkeypatch)

    api.review(repo, gate=PAIR, item="T1", branch="feat")

    critic = _gates(repo)["critic"]
    assert critic.outcome == "passed", critic.reason
    assert critic.evidence["reviewer"] == "other"


def test_a_retry_on_another_reviewer_is_kept_under_its_own_name(repo, endpoint, monkeypatch):
    """The first reviewer loses one chunk, the second one reviews it (roborev 8003)."""
    first = _reviewer("fake", '"critic"') + "max_chunk_chars = 1200\n"
    second = first.replace('"fake"', '"other"').replace("gemini-2.5-pro", "gemini-3")
    _setup(repo)
    (repo / ".ddflow" / "config.toml").write_text(
        '[worktree]\nenabled = false\n[review]\npriority_default = ["fake", "other"]\n'
        + first
        + second
    )
    for name in ("y.py", "z.py"):
        (repo / name).write_text("".join(f"v{n} = {n}  # a line of {name}\n" for n in range(40)))
    _git(repo, "add", "y.py", "z.py")
    _git(repo, "commit", "-qm", "more work")

    def loses_one(url, payload, headers, timeout_s):
        diff = payload["messages"][-1]["content"].partition("## Diff")[2]
        if payload["model"] == "gemini-2.5-pro" and "a line of z.py" in diff:
            return None, "HTTP 500: lost"
        return endpoint(url, payload, headers, timeout_s)

    monkeypatch.setattr(RV, "_post_json", loses_one)
    api.review(repo, gate="critic", item="T1", branch="feat")

    kept = _gates(repo)["critic"].evidence["review_sources"]
    assert [s["reviewer"] for s in kept] == ["fake", "other"], kept
    assert all(r.startswith("fake:") for r in kept[0]["replies"]) and kept[0]["replies"]
    assert all(r.startswith("other:") for r in kept[1]["replies"]) and kept[1]["replies"]


def test_a_gates_own_earlier_answer_stays_its_answer_and_is_named(repo, endpoint):
    """Asked the same again about the same code it got the same reply: no other gate's, so it holds."""
    _setup(repo)
    for _round in range(2):
        out = api.review(repo, gate="critic", item="T1", branch="feat", full=True)
    assert endpoint.prompts[0] == endpoint.prompts[1], "not the case this test is about"
    assert "a reply of an earlier round again" in out.data["text"], out.data["text"]
    assert _gates(repo)["critic"].outcome == "passed"


def test_a_combined_review_says_in_the_record_that_it_is_one_review(repo, endpoint):
    _setup(repo, "[review]\ncombined_under_lines = 150\n")
    for _round in range(2):  # the second one must not read the first one's copy as another gate's
        api.review(repo, gate=PAIR, item="T1", branch="feat")
        gates = _gates(repo)
        for gate in PAIR.split(","):
            assert gates[gate].outcome == "passed", gates[gate].reason
            assert gates[gate].evidence["combined_gates"] == PAIR.split(",")
        assert (
            gates["critic"].evidence["review_sources"]
            == gates["rubber_duck"].evidence["review_sources"]
        )
    assert "rubber_duck:" in endpoint.prompts[0] and "critic:" in endpoint.prompts[0]


@pytest.mark.parametrize(
    "path",
    [
        "src/merge.py",
        "src/write_guard.py",
        "tools/hooks/run.sh",
        "src/lease_check.py",
        "a/gates/x.py",
    ],
)
def test_a_high_risk_file_gets_two_reviews(repo, endpoint, path):
    _setup(repo, "[review]\ncombined_under_lines = 150\n")
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text("y = 1\n")
    _git(repo, "add", path)
    _git(repo, "commit", "-qm", "a high-risk file")

    out = api.review(repo, gate=PAIR, item="T1", branch="feat")

    assert len(endpoint.prompts) == 2 and endpoint.prompts[0] != endpoint.prompts[1]
    assert f"{path} is high-risk" in out.data["text"], out.data["text"]
    assert not any("combined_gates" in g.evidence for g in _gates(repo).values())


@pytest.mark.parametrize("away", ["delete", "rename"])
def test_a_high_risk_file_that_goes_away_gets_two_reviews(repo, endpoint, away):
    (repo / "write_guard.py").write_text("".join(f"g{n} = {n}\n" for n in range(20)))
    _git(repo, "add", "write_guard.py")
    _git(repo, "commit", "-qm", "a guard")
    _setup(repo, "[review]\ncombined_under_lines = 150\n")
    _git(
        repo,
        *(["rm", "-q"] if away == "delete" else ["mv"]),
        "write_guard.py",
        *(["plain.py"] if away == "rename" else []),
    )
    _git(repo, "commit", "-qm", away)
    api.review(repo, gate=PAIR, item="T1", branch="feat")
    assert len(endpoint.prompts) == 2


def test_an_ordinary_file_and_an_emptied_list_still_combine(repo, endpoint):
    """`release.py` is no lease; a project that empties the list gets the combined review everywhere."""
    _setup(repo, "[review]\ncombined_under_lines = 150\n")
    (repo / "release.py").write_text("y = 1\n")
    _git(repo, "add", "release.py")
    _git(repo, "commit", "-qm", "an ordinary file")
    api.review(repo, gate=PAIR, item="T1", branch="feat")
    assert len(endpoint.prompts) == 1

    config = repo / ".ddflow" / "config.toml"
    config.write_text(config.read_text() + "risk_globs = []\n")
    (repo / "merge.py").write_text("z = 1\n")
    _git(repo, "add", "merge.py")
    _git(repo, "commit", "-qm", "a high-risk file")
    api.review(repo, gate=PAIR, item="T1", branch="feat")
    assert len(endpoint.prompts) == 2
    assert _gates(repo)["critic"].evidence["combined_gates"] == PAIR.split(",")


def test_a_gates_own_record_that_cannot_be_read_back_stops_nothing(repo, endpoint):
    """Only the remark that a reply came again needs it; the new answer stands without it."""
    _setup(repo)
    config = repo / ".ddflow" / "config.toml"
    config.write_text(
        config.read_text() + "[log]\nevidence_blobs = true\nevidence_blob_min_bytes = 1\n"
        'evidence_blob_keys = ["review_sources"]\n'
    )
    api.review(repo, gate="critic", item="T1", branch="feat")
    blobs = [p for p in (repo / ".ddflow" / "blobs").rglob("*") if p.is_file()]
    assert blobs, "not the case this test is about"
    for blob in blobs:
        blob.unlink()
    (repo / "x.py").write_text("x = 2\n")
    _git(repo, "commit", "-qam", "more")
    out = api.review(repo, gate="critic", item="T1", branch="feat", full=True)
    assert out.exit == 0 and _gates(repo)["critic"].outcome == "passed", out.reason


def test_a_question_that_was_never_sent_is_not_noted_as_asked(monkeypatch):
    """The total budget is spent before the first request: another gate may still ask the same."""
    from ddflow.services.review import runner_race
    from ddflow.services.review.model import Reviewer

    monkeypatch.setattr(runner_race, "_bounded", lambda *_a: pytest.fail("a request was sent"))
    rev = Reviewer(name="fake", kind="command", command="true", model="m", total_budget_s=1)
    origin = {"questions": [], "replies": []}
    got = runner_race._race(rev, "sys", ["one", "two"], 0.0, origin=origin)
    assert all("exhausted" in error for _text, error in got), got
    assert origin == {"questions": [], "replies": []}


def test_a_retry_answered_with_the_other_gates_reply_recovers_nothing(repo, endpoint, monkeypatch):
    """A retry's answer is judged by itself before it is folded into the first reviewer's round."""
    first = _reviewer("fake", '"critic"') + "max_chunk_chars = 1200\n"
    second = first.replace('"fake"', '"other"').replace("gemini-2.5-pro", "gemini-3")
    second = second.replace('gates = ["critic"]', 'gates = ["critic", "rubber_duck"]')
    _setup(repo)
    (repo / ".ddflow" / "config.toml").write_text(
        '[worktree]\nenabled = false\n[review]\npriority_default = ["fake", "other"]\n'
        + first
        + second
    )
    for name in ("y.py", "z.py"):
        (repo / name).write_text("".join(f"v{n} = {n}  # a line of {name}\n" for n in range(40)))
    _git(repo, "add", "y.py", "z.py")
    _git(repo, "commit", "-qm", "more work")

    def one_id(url, payload, headers, timeout_s):
        diff = payload["messages"][-1]["content"].partition("## Diff")[2]
        if payload["model"] == "gemini-2.5-pro" and "a line of z.py" in diff:
            return None, "HTTP 500: lost"
        body, err = endpoint(url, payload, headers, timeout_s)
        return (
            {**body, "id": "same", "created": 1} if payload["model"] == "gemini-3" else body
        ), err

    monkeypatch.setattr(RV, "_post_json", one_id)
    api.review(repo, gate="rubber_duck", item="T1", branch="feat")
    assert _gates(repo)["rubber_duck"].outcome == "passed"
    api.review(repo, gate="critic", item="T1", branch="feat")
    critic = _gates(repo)["critic"]
    assert critic.outcome != "passed", critic.evidence
    assert "no second review for critic" in json.dumps(critic.evidence), critic.evidence
