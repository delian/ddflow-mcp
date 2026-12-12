"""B-kilo-lane-asks-confirmation-in-headless-run: a headless lane that ends its turn asking the
(absent) user to confirm is told to proceed, through the same resume route, bounded.
Fakes only: no agent, no network."""

from __future__ import annotations

import importlib
from types import SimpleNamespace as NS

from ddflow.api import spawn_supervise as SS
from ddflow.core import eventkinds  # noqa: F401
from ddflow.services.engines import stream_map
from ddflow.services.lanes import ended as EN
from ddflow.services.lanes import opencode as OC


class _Lazy:
    """The module under test, imported at first use: before the fix a test FAILS, not collects."""

    def __getattr__(self, name):
        return getattr(importlib.import_module("ddflow.services.lanes.reoffer"), name)


RO = _Lazy()
ASKED = (
    "Reconciling the item's stale base requires ddflow sync ... which performs a git merge. "
    "Please confirm this mutation before I proceed; I'll request separate confirmation before "
    "any required commit."
)


def _ev(event, **f):
    return NS(event=event, fields=f, seq=0)


def test_confirmation_text_is_detected():
    assert RO.asks_confirmation(ASKED)
    assert RO.asks_confirmation("I did the work.\nShall I proceed?")
    assert RO.asks_confirmation("Let me know if you want me to continue.")
    assert not RO.asks_confirmation("Done: merged and completed the item.")
    assert not RO.asks_confirmation("")


def test_last_text_must_be_the_final_prose():
    done = [_ev("settled", text=ASKED), _ev("tool", name="bash"), _ev("settled", text="All done.")]
    assert RO.last_text(done) == "All done."
    asked = [_ev("tool", name="bash"), _ev("settled", text=ASKED), _ev("usage", tokens=1)]
    assert RO.last_text(asked) == ASKED
    assert RO.last_text([_ev("tool"), _ev("settled", text=ASKED), _ev("tool")]) == ""


def test_real_stream_text_is_found():
    line = '{"type":"text","sessionID":"s","part":{"text":"Please confirm before I proceed."}}'
    evs = list(stream_map.map_stream([line], stream_map.parse_rules(list(OC.STREAM_RULES))))
    assert RO.asks_confirmation(RO.last_text(evs))


def test_reoffer_only_unfinished_asking_and_under_the_cap():
    evs = [_ev("settled", text=ASKED)]
    ok = lambda **k: RO.should_reoffer({"class": EN.UNFINISHED}, evs, resumes=0, cap=2, **k)  # noqa: E731
    assert ok()
    assert not RO.should_reoffer({"class": EN.UNFINISHED}, evs, resumes=2, cap=2)
    assert not RO.should_reoffer({"class": EN.UNFINISHED}, evs, resumes=0, cap=0)
    assert not RO.should_reoffer({"class": EN.OK}, evs, resumes=0, cap=2)
    assert not RO.should_reoffer(
        {"class": EN.UNFINISHED}, [_ev("settled", text="stopped.")], resumes=0, cap=2
    )


def test_answer_names_authorisation_and_the_sanctioned_route():
    a = RO.ANSWER.lower()
    assert "proceed" in a and "authoris" in a and "ddflow wait" in a


def test_supervisor_resumes_with_the_answer(monkeypatch, tmp_path):
    from ddflow.api import spawn_run

    calls = []
    monkeypatch.setattr(
        spawn_run, "resume", lambda repo, lane, task="", agent="": calls.append((lane, task, agent))
    )
    e = NS(resumes=0, holder="h")
    SS._reoffer(tmp_path, "lane1", e, {"class": EN.UNFINISHED}, [_ev("settled", text=ASKED)], 2)
    assert calls == [("lane1", RO.ANSWER, "h")]
    SS._reoffer(
        tmp_path,
        "lane1",
        NS(resumes=2, holder="h"),
        {"class": EN.UNFINISHED},
        [_ev("settled", text=ASKED)],
        2,
    )
    assert len(calls) == 1


def test_other_phrasings():
    assert RO.asks_confirmation("I need your approval before I can continue.")
    assert RO.asks_confirmation("Your confirmation is required before I can run ddflow sync.")
    assert RO.asks_confirmation("Confirm this before the merge.")


def test_spent_budget_leaves_a_visible_ask(monkeypatch, tmp_path):
    from ddflow.services.lanes import registry as REG

    seen = {}
    monkeypatch.setattr(REG, "update", lambda repo, lane, **kw: seen.update(kw))
    SS._reoffer(
        tmp_path,
        "l",
        NS(resumes=2, holder="h"),
        {"class": EN.UNFINISHED},
        [_ev("settled", text="x" * 400 + ASKED)],
        2,
    )
    assert "asked for confirmation" in seen["detail"] and "Please confirm" in seen["detail"]
    assert "spawn resume l --task" in seen["detail"]


def test_a_refused_resume_leaves_the_ask_visible(monkeypatch, tmp_path):
    from ddflow.api import spawn_run
    from ddflow.services.lanes import registry as REG

    seen = {}
    monkeypatch.setattr(REG, "update", lambda repo, lane, **kw: seen.update(kw))
    monkeypatch.setattr(spawn_run, "resume", lambda *a, **k: NS(exit=3, reason="max_resumes"))
    SS._reoffer(
        tmp_path,
        "l",
        NS(resumes=0, holder="h"),
        {"class": EN.UNFINISHED},
        [_ev("settled", text=ASKED)],
        2,
    )
    assert "Please confirm" in seen["detail"]
    assert "refused (max_resumes)" in seen["detail"] and "spawn resume l --task" in seen["detail"]


def test_waiting_for_your_confirmation_and_a_long_tail():
    assert RO.asks_confirmation("I'll wait for your confirmation before running ddflow sync.")
    assert RO.asks_confirmation("Waiting for confirmation before I run ddflow sync.")
    assert RO.asks_confirmation(ASKED + " The worktree is clean. " * 40)
    assert RO.asks_confirmation("I need your approval before I can continue.\n\n" + "x" * 700)


def test_negations_and_statements_are_not_asks():
    for t in (
        "No need to wait for approval; the brief already authorises this.",
        "I can confirm that the worktree is clean; the gate is unavailable.",
        "No further approval is needed for the merge.",
        "No additional confirmation is required; all gates pass.",
        "I no longer need your approval; the sync fast-forwarded cleanly.",
        "The test results confirm that all gates pass.",
        "I do not need your approval; the work is complete.",
        "No confirmation is required; all gates pass.",
        "I confirm that the base is stale. Stopping with gate g2 red.",
        "I did not require your approval for the sync. Stopping.",
    ):
        assert not RO.asks_confirmation(t), t


def test_a_live_ask_sharing_a_sentence_with_past_or_negated_words():
    for t in (
        "The base was stale, so please confirm before I proceed.",
        "I already resolved the conflict and need your approval to run ddflow sync.",
        "I need your approval because the worktree is not clean.",
        "There are no blockers, but I need your approval to merge.",
        "Waiting for your approval, without which I cannot merge.",
        "**Confirm this before the merge.**",
    ):
        assert RO.asks_confirmation(t), t


def test_a_live_ask_beside_past_words_and_longer():
    for t in (
        "Please confirm this mutation of the approved base before I proceed.",
        "Earlier the sync failed, so please confirm this mutation before I proceed.",
        "You approved the earlier sync, but please confirm this merge before I proceed.",
        "The sync takes longer than expected, so I need your confirmation.",
    ):
        assert RO.asks_confirmation(t), t


def test_a_resume_result_without_an_exit_is_a_failure(monkeypatch, tmp_path):
    from ddflow.api import spawn_run
    from ddflow.services.lanes import registry as REG

    seen = {}
    monkeypatch.setattr(REG, "update", lambda repo, lane, **kw: seen.update(kw))
    monkeypatch.setattr(spawn_run, "resume", lambda *a, **k: None)
    SS._reoffer(
        tmp_path,
        "l",
        NS(resumes=0, holder="h"),
        {"class": EN.UNFINISHED},
        [_ev("settled", text=ASKED)],
        2,
    )
    assert "refused" in seen["detail"] and "Please confirm" in seen["detail"]


def test_a_negator_in_an_earlier_clause_does_not_hide_a_live_ask():
    for t in (
        "No blockers remain \u2014 I need your confirmation to proceed.",
        "The base is not synced and I need your approval to merge.",
        "The worktree is not clean but I need your approval to merge.",
        "Waiting on your approval to merge.",
    ):
        assert RO.asks_confirmation(t), t
