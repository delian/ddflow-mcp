"""AWY-digest: what the operator reads after an away window: what was shipped, what waits for them, what was
decided without them and by whom, and what is not done. An empty part and an unreadable one differ."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from approvals_policy_support import _a_person_fixture  # noqa: F401
from away_support import away_cfg, claim_canon, item_with_a_vanished_holder, opened, state_of
from conftest import run_cli

from ddflow.api.reporting import digest_away as DA
from ddflow.core import clock
from ddflow.infra.log import EventLog
from ddflow.services.approvals import consume as C
from ddflow.services.approvals import policy as PO
from ddflow.services.approvals import sites
from ddflow.services.approvals.canon import Canon
from ddflow.services.ask import engine as E
from ddflow.services.away import digest as AD
from ddflow.services.away import window as AW

T0 = datetime(2026, 12, 30, 20, 0, tzinfo=UTC)  # 22:00 in Sofia


@pytest.fixture
def at(monkeypatch):
    now = [T0]
    monkeypatch.setattr(clock, "now_utc", lambda: now[0])
    return now


@pytest.fixture
def proj(repo):
    return item_with_a_vanished_holder(repo)


def _night(repo, at):
    """A window of eight hours, and in it: one rule used, one item completed over an unproven check, one
    skipped gate, one item left, one question nobody answered."""
    cfg = away_cfg(max_uses=9)
    opened(repo, cfg, at, hours=8)
    log = EventLog(repo, "bot")
    at[0] = T0 + timedelta(hours=1)
    assert C.operator_gate(log, cfg, claim_canon(), reason="its lane is gone").ok
    for tid in ("DONE", "LEFT"):
        assert (
            run_cli(repo, "task", "add", tid, "--title", f"{tid} fixture", "--globs", f"{tid}.py")[
                0
            ]
            == 0
        )
        log.append(
            "lease.acquired",
            tid,
            {"holder": "bot", "at": at[0].timestamp(), "ttl_s": 1800, "globs": []},
        )
    log.append("gate.partial", "DONE", {"gate": "ci", "by": "bot", "reason": "half of it ran"})
    log.append("gate.skipped", "DONE", {"gate": "critic", "by": "bot", "reason": "docs only"})
    log.append(
        "item.completed",
        "DONE",
        {"forced": True, "overridden": ["ci=partial"], "override_by": "bot", "gates": {}},
    )
    log.append(
        "gate.unavailable", "LEFT", {"gate": "unit_tests", "by": "bot", "reason": "no runner"}
    )
    log.append("gate.partial", "LEFT", {"gate": "ci", "by": "bot", "reason": "cut"})
    canon = Canon(verb="cleanup.force", agent="bot", item="LEFT", state="s")
    PO.record_auto(log, cfg, canon, "its tree went", "baseline_red_auto")
    E.request(
        log,
        cfg,
        subject="q:1",
        digest="d1",
        text="Which colour?",
        command=E.Command(verb="config.set", tier="T2", min_level=1),
    )
    return cfg


def _report(repo, cfg, at, **kw):
    return DA._report(repo, EventLog(repo, "bot"), cfg, state_of(repo), at[0].timestamp(), **kw)


def _full(repo, cfg, at):
    return _report(repo, cfg, at, every=True)


def _part(data, ident):
    return next(s for s in data["parts"] if s["id"] == ident)


# --- the falsifier ---------------------------------------------------------------------------------


def test_digest_lists_parked_provisional_forced_and_skipped_with_defaults(proj, at):
    cfg = _night(proj, at)
    at[0] = T0 + timedelta(hours=9)
    data = _full(proj, cfg, at)
    text = data["text"]
    order = ["# away report", "## what the window allowed", "## shipped", "## needs you", "## decided for you", "## health",
             "## not done, and why", "not shown yet:"]  # fmt: skip
    assert [text.index(p) for p in order] == sorted(text.index(p) for p in order)
    assert "DONE" in _part(data, "shipped")["lines"][0] + "".join(_part(data, "shipped")["lines"])
    decided = "\n".join(_part(data, "decided")["lines"])
    assert "ci=partial" in decided and "critic" in decided and "docs only" in decided
    assert "ddflow itself, baseline_red_auto" in decided and "CANNOT BE UNDONE" in decided
    needs = _part(data, "needs")["lines"][0]
    assert needs.startswith("NEW ") and "config.set" in needs and "default: " in needs
    left = "\n".join(_part(data, "not_done")["lines"])
    assert "LEFT: " in left and "not proven: ci (partial), unit_tests (unavailable)" in left
    assert "AWY-provisional" in text and "OD-sinks" in text and "OD-export" in text


# --- decided for you -------------------------------------------------------------------------------


def test_each_approval_is_counted_under_what_gave_it(proj, at):
    cfg = _night(proj, at)
    log = EventLog(proj, "bot")
    PO._approved(
        log,
        cfg,
        Canon(verb="claim.force", agent="bot", item="LEFT", state="x"),
        "again",
        PO.RETRY_RULE_ID,
        notify=3,
    )
    PO._approved(
        log,
        cfg,
        Canon(verb="approve.partial", agent="bot", item="LEFT", target="ci", state="x"),
        "r",
        "accept_baseline_red",
    )
    at[0] = T0 + timedelta(hours=9)
    by = _part(_report(proj, cfg, at), "decided")["data"]["by"]
    assert by == {
        "the away window, rule claim_unavailable": 1,
        "a standing rule, accept_baseline_red": 1,
        "the retry rule, after requests nobody answered": 1,
        "ddflow itself, baseline_red_auto": 1,
    }


def test_what_you_answered_yourself_is_not_decided_for_you(proj, at):
    cfg = _night(proj, at)
    data = _part(_report(proj, cfg, at), "decided")["data"]
    assert (data["you"], data["questions"]) == (0, 1)  # the window was opened by a question


def test_what_cannot_be_undone_comes_first_and_the_rest_says_how(proj, at):
    cfg = _night(proj, at)
    at[0] = T0 + timedelta(hours=9)
    part = _part(_report(proj, cfg, at), "decided")
    assert part["data"]["rows"][0]["verb"] == "cleanup.force" and part["data"]["rows"][0]["lasting"]
    lines = "\n".join(part["lines"])
    assert (
        lines.index("CANNOT BE UNDONE") < lines.index("cleanup.force") < lines.index("claim.force")
    )
    assert "ddflow release T1" in lines


def test_every_gated_verb_is_known_to_be_undoable_or_not():
    verbs = {s.verb for s in sites.SITES}
    assert verbs == set(AD.UNDO) | set(AD.LASTING) and not set(AD.UNDO) & set(AD.LASTING)


def test_every_command_named_to_undo_something_exists(proj):
    named = {c.split("`")[0] for text in AD.UNDO.values() for c in text.split("`ddflow ")[1:]}
    assert len(named) > 5
    for words in named:
        verbs = [w for w in words.split() if w.isalpha() and w.islower()]
        code, out, err = run_cli(proj, *verbs, "--help")
        assert code == 0, f"ddflow {words}: {out + err}"


def test_a_verb_nobody_classified_counts_as_lasting():
    assert AD.lasting("some.new.verb") is True


# --- not done --------------------------------------------------------------------------------------


def test_an_unfinished_item_says_which_checks_prove_nothing(proj, at):
    cfg = _night(proj, at)
    at[0] = T0 + timedelta(hours=9)
    part = _part(_report(proj, cfg, at), "not_done")
    row = next(r for r in part["data"]["items"] if r["id"] == "LEFT")
    assert row["not_proven"] == {"ci": "partial", "unit_tests": "unavailable"}
    assert "not proven: ci (partial), unit_tests (unavailable)" in "\n".join(part["lines"])
    assert part["data"]["unanswered"] and "Which colour?" not in str(part["data"]["items"])


def test_a_shipped_item_with_an_unproven_check_says_so(proj, at):
    cfg = _night(proj, at)
    part = _part(_report(proj, cfg, at), "shipped")
    assert part["data"]["items"][0]["not_proven"] == {"ci": "partial", "critic": "skipped"}
    assert (part["data"]["waiting_for_main"], part["data"]["not_proven_otherwise"]) == (0, 1)


def _task(repo, tid: str) -> None:
    assert run_cli(repo, "task", "add", tid, "--title", tid, "--globs", f"{tid}.py")[0] == 0


def _ends(log, tid: str, gate: str, outcome: str, evidence: dict) -> None:
    said = {"gate": gate, "by": "bot", "reason": "r", "evidence": evidence}
    log.append(f"gate.{outcome}", tid, said)
    log.append("item.completed", tid, {"gates": {}})


CUT = {"ci_scope": {"scope": "selected", "deferred": True, "cut": 3, "reached": 9}}
SETTLED = {"ci_scope": {"scope": "deferred-run", "covered": True, "sha": "abc123def4567"}}


def test_a_check_left_to_mains_whole_run_is_told_from_one_that_proves_nothing(proj, at):
    cfg = away_cfg()
    opened(proj, cfg, at, hours=8)
    log = EventLog(proj, "bot")
    for tid in ("WAITS", "PROVEN", "BAD"):
        _task(proj, tid)
    _ends(log, "WAITS", "ci", "partial", CUT)
    _ends(log, "PROVEN", "ci", "passed", SETTLED)
    _ends(log, "BAD", "ci", "unavailable", {})
    part = _part(_full(proj, cfg, at), "shipped")
    rows = {i["id"]: i for i in part["data"]["items"]}
    assert rows["WAITS"]["waits_for_main"] == ["ci"] and rows["WAITS"]["not_proven"] == {}
    assert rows["PROVEN"]["proven_by_main"] == "abc123def456" and rows["PROVEN"]["not_proven"] == {}
    assert rows["BAD"]["not_proven"] == {"ci": "unavailable"}
    said = "\n".join(part["lines"])
    assert "waits for main's whole run: ci" in said and "proven by main's whole run" in said
    assert part["data"]["items"][0]["id"] == "BAD", "what to look at comes first"


def test_a_later_whole_run_that_holds_the_item_proves_an_older_partial_ci(proj, at):
    cfg = away_cfg()
    opened(proj, cfg, at, hours=8)
    log = EventLog(proj, "bot")
    _task(proj, "OLD")
    red = {"gate": "ci", "by": "bot", "reason": "baseline-red", "evidence": {}}
    log.append("gate.partial", "OLD", red)
    at[0] += timedelta(minutes=1)
    covering = {"covering_tree_sha": "feedbeef00001111+clean", "scope": "covered"}
    _ends(log, "OLD", "unit_tests", "passed", covering)
    row = _part(_report(proj, cfg, at), "shipped")["data"]["items"][0]
    assert row["not_proven"] == {} and row["proven_by_main"] == "feedbeef0000"


def test_a_whole_run_from_before_an_unproven_check_does_not_call_the_item_proven(proj, at):
    cfg = away_cfg()
    opened(proj, cfg, at, hours=8)
    log = EventLog(proj, "bot")
    _task(proj, "NEWER")
    log.append("gate.passed", "NEWER", {"gate": "ci", "by": "bot", "evidence": SETTLED})
    at[0] += timedelta(minutes=1)
    _ends(log, "NEWER", "unit_tests", "partial", {})
    row = _part(_report(proj, cfg, at), "shipped")["data"]["items"][0]
    assert row["not_proven"] == {"unit_tests": "partial"} and row["proven_by_main"] == ""


def test_an_item_completed_reopened_and_given_up_does_not_read_as_completed(proj, at):
    cfg = _night(proj, at)
    log = EventLog(proj, "bot")
    at[0] += timedelta(minutes=5)
    log.append("item.reopened", "DONE", {"reason": "it broke"})
    log.append("item.abandoned", "DONE", {"reason": "not wanted"})
    items = _part(_report(proj, cfg, at), "shipped")["data"]["items"]
    assert items[0]["how"] == "completed, then abandoned"


def test_an_item_that_was_reopened_is_not_done(proj, at):
    cfg = _night(proj, at)
    at[0] += timedelta(minutes=5)
    EventLog(proj, "bot").append("item.reopened", "DONE", {"reason": "it broke"})
    at[0] += timedelta(minutes=5)
    data = _report(proj, cfg, at)
    assert "DONE" in [i["id"] for i in _part(data, "not_done")["data"]["items"]]
    assert _part(data, "shipped")["data"]["items"][0]["how"] == "completed, open again"


def test_an_item_reopened_after_the_window_was_done_in_it(proj, at):
    cfg = _night(proj, at)
    at[0] = T0 + timedelta(hours=9)
    EventLog(proj, "bot").append("item.reopened", "DONE", {"reason": "it broke"})
    at[0] = T0 + timedelta(hours=10)
    data = _report(proj, cfg, at)
    assert "DONE" not in [i["id"] for i in _part(data, "not_done")["data"]["items"]]
    assert _part(data, "shipped")["data"]["items"][0]["how"] == "completed, open again"


def test_a_rules_cap_is_shown_against_its_uses_for_one_item(proj, at):
    cfg = _night(proj, at)
    log = EventLog(proj, "bot")
    PO._approved(
        log,
        cfg,
        Canon(verb="claim.force", agent="b", item="LEFT", state="x"),
        "r",
        "claim_unavailable",
    )
    for target in ("ci", "critic"):  # another target is another use
        canon = Canon(verb="claim.force", agent="b", item="LEFT", target=target, state="x")
        PO._approved(log, cfg, canon, "r", "claim_unavailable")
    rules = _part(_report(proj, cfg, at), "summary")["data"]["rules"]
    assert rules["claim_unavailable"] == {"used": 4, "most_for_one": 1, "cap": 9}


def test_a_report_as_of_an_earlier_time_knows_no_later_end(proj, at):
    cfg = _night(proj, at)
    then = at[0].timestamp()
    at[0] = T0 + timedelta(hours=2)
    AW.close(EventLog(proj, "bot"), why="back early")
    assert AD.last_period(state_of(proj), cfg, then).over.startswith("still open")


# --- the time it covers ----------------------------------------------------------------------------


def test_it_covers_the_window_and_nothing_after_its_end(proj, at):
    cfg = _night(proj, at)
    at[0] = T0 + timedelta(hours=8, minutes=1)
    EventLog(proj, "bot").append("item.completed", "LEFT", {"gates": {}})
    at[0] = T0 + timedelta(hours=9)
    data = _report(proj, cfg, at)
    assert [i["id"] for i in _part(data, "shipped")["data"]["items"]] == ["DONE"]
    row = next(r for r in _part(data, "not_done")["data"]["items"] if r["id"] == "LEFT")
    assert row["why"].startswith("finished after the window")
    assert "ended as planned" in data["text"]


def test_a_window_that_was_ended_early_is_still_reported(proj, at):
    cfg = _night(proj, at)
    at[0] = T0 + timedelta(hours=2)
    AW.close(EventLog(proj, "bot"), why="back early")
    at[0] = T0 + timedelta(hours=3)
    data = _report(proj, cfg, at)
    assert data["end"] == clock.iso_at((T0 + timedelta(hours=2)).timestamp(), timespec="seconds")
    assert "ended early" in data["text"] and "back early" in data["text"]


def test_in_an_open_window_it_covers_the_time_so_far(proj, at):
    cfg = _night(proj, at)
    assert "still open" in _report(proj, cfg, at)["text"]


def test_a_repeated_window_reports_its_last_night(proj, at):
    cfg = away_cfg()
    opened(proj, cfg, at, start="23:00", until="07:30", days="daily")
    at[0] = T0 + timedelta(days=2, hours=14)  # Saturday noon
    data = _report(proj, cfg, at)
    assert data["start"] == "2027-01-01T21:00:00Z" and data["end"] == "2027-01-02T05:30:00Z"


def test_a_window_that_has_not_begun_is_none_yet(proj, at):
    cfg = away_cfg()
    opened(proj, cfg, at, start="23:00", until="07:30")
    assert AD.last_period(state_of(proj), cfg, at[0].timestamp()) is None


def test_without_a_window_a_since_is_asked_for_and_enough(proj):
    code, out, err = run_cli(proj, "digest", "--away")
    assert code == 2 and "--since" in out + err
    code, out, err = run_cli(proj, "--json", "digest", "--away")
    assert code == 2 and "--since" in out + err and "Traceback" not in err
    code, out, err = run_cli(proj, "digest", "--away", "--since", "8h", "--all")
    assert code == 0, err
    assert "no away window" in out and "## not done, and why" in out


# --- empty is not unreadable -----------------------------------------------------------------------


def test_an_empty_part_says_none_and_an_unreadable_one_says_why(proj, at, monkeypatch):
    cfg = away_cfg()
    opened(proj, cfg, at, hours=8)
    monkeypatch.setattr(AD, "not_done", lambda *a, **k: (_ for _ in ()).throw(OSError("disk gone")))
    data = _full(proj, cfg, at)
    assert (
        _part(data, "shipped")["status"] == "empty"
        and "nothing was completed or merged" in data["text"]
    )
    bad = _part(data, "not_done")
    assert bad["status"] == "unreadable" and "could not be read: OSError: disk gone" in data["text"]
    assert data["unreadable"] == ["not_done"]


def test_the_first_text_fits_on_a_phone_and_names_the_way_to_the_rest(proj, at):
    cfg = _night(proj, at)
    text = _report(proj, cfg, at)["text"]
    assert len(text.splitlines()) <= 15 and max(map(len, text.splitlines())) <= 200, text
    wanted = ("shipped", "needs you", "cannot be undone", "cleanup.force", "main", "not done")
    for said in (*wanted, "--away --all"):
        assert said in text.lower(), said


def test_an_unreadable_part_is_said_in_the_short_text_too(proj, at, monkeypatch):
    cfg = _night(proj, at)
    gone = lambda *a, **k: (_ for _ in ()).throw(OSError("disk gone"))  # noqa: E731
    monkeypatch.setattr(AD, "decided", gone)
    text = _report(proj, cfg, at)["text"]
    assert "decided for you: could not be read: OSError: disk gone" in text


def test_the_same_state_and_time_give_the_same_text(proj, at):
    cfg = _night(proj, at)
    assert _report(proj, cfg, at)["text"] == _report(proj, cfg, at)["text"]


def test_the_machine_view_has_the_parts_and_no_text(proj):
    code, out, err = run_cli(proj, "--json", "digest", "--away", "--since", "8h")
    data = json.loads(out)
    assert code == 0, err
    assert [p["id"] for p in data["parts"]] == [
        "summary",
        "shipped",
        "needs",
        "decided",
        "health",
        "not_done",
    ]
    assert "text" not in data and data["not_shown"]
