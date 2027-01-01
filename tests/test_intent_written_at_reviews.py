"""INT-written-at: the regressions the reviews of the change asked for, one section per round.

The behaviour itself is in `test_intent_written_at`, whose fixtures and helpers these share."""

from __future__ import annotations

import dataclasses
from pathlib import Path

from conftest import run_cli
from helpers import state_as_reader as state
from test_intent_written_at import (  # noqa: F401  (_a_person: the autouse fixture)
    _a_person,
    _adopted,
    _data,
    _events,
    _filed,
    _git,
    _land,
    _measure,
)

from ddflow.core.events import Event
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import freshness as FR
from ddflow.services.intent import written_at as WA

# --- review findings (roborev job 7598) -----------------------------------------------------


def test_clearing_the_body_is_a_description_edit_and_is_stamped(repo):
    """`--body ""` rewrites the description (to nothing): it carries the tip of that moment, so
    the fold does not drop the stamp and freshness does not fall back to the lookup by time."""
    _filed(repo)
    moved = _land(repo, "mine/b.py")
    code, out, err = run_cli(repo, "update", "T", "--body", "")
    assert code == 0, (out, err)
    assert _data(repo, "task.updated", "T")[-1]["written_at"] == {"base": "main", "sha": moved}
    f = _measure(repo)
    assert (f.how, f.since, f.event) == ("recorded", moved, "edit")


def test_a_stamp_taken_on_another_base_is_not_measured_against_this_one(repo):
    """Filed on main, later bound to develop: `main@M..develop` would count the commits develop
    already had when the task was filed. The stamp is used only for the base it was taken on;
    otherwise the measure is the lookup by time on the measured base, as before the stamp."""
    _adopted(repo)
    _git(repo, "checkout", "-q", "-b", "develop")
    old = _land(repo, "mine/old.py", date="2000-01-01T00:00:00+0000")  # on develop before filing
    _git(repo, "checkout", "-q", "main")
    assert run_cli(repo, "phase", "add", "P", "--title", "phase")[0] == 0
    assert run_cli(
        repo, "task", "add", "T", "--phase", "P", "--title", "t", "--globs", "mine/*.py"
    )[0] == 0  # fmt: skip
    st = state(repo)
    assert st.items["T"].written_at["base"] == "main"
    st.items["T"].base = "develop"
    f = FR.measure(repo, st, _events(repo), "T")
    assert f is not None and (f.how, f.since, f.touching) == ("filed", old, 0)
    _git(repo, "checkout", "-q", "develop")
    _land(repo, "mine/new.py")
    _git(repo, "checkout", "-q", "main")
    f = FR.measure(repo, st, _events(repo), "T")
    assert f is not None and (f.how, f.touching, f.files) == ("filed", 1, ("mine/new.py",))


# --- review finding (roborev job 7600): the batch door -------------------------------------


def test_an_authored_batch_body_edit_is_stamped_and_its_answer_is_unchanged(repo):
    from ddflow.api import batch as B

    _filed(repo)
    moved = _land(repo, "mine/b.py")
    out = B.apply(repo, [{"id": "T", "body": "rewritten in a batch"}, {"id": "P", "priority": 9}])
    assert out.ok, out
    assert _data(repo, "task.updated", "T")[-1]["written_at"] == {"base": "main", "sha": moved}
    assert "written_at" not in _data(repo, "phase.updated", "P")[-1]  # no description edit
    assert [e["changed"] for e in out.data["edits"]] == [["body"], ["priority"]]
    f = _measure(repo)
    assert (f.how, f.since, f.event) == ("recorded", moved, "edit")


def test_a_batch_derived_from_the_state_records_no_stamp(repo):
    """A roadmap-review apply or its rollback derives its entries from the state: a rollback
    restores an OLDER text, which was not written against today's tip. No stamp, so the fold
    drops the item's and freshness looks the commit up by time."""
    from ddflow.api import batch as B

    _filed(repo)
    _land(repo, "mine/b.py")
    out = B.apply(repo, lambda _st: [{"id": "T", "body": "restored text"}])
    assert out.ok, out
    assert "written_at" not in _data(repo, "task.updated", "T")[-1]
    assert state(repo).items["T"].written_at == {}
    assert _measure(repo).how == "edit"


# --- review finding (roborev job 7602): a batch stamps each item's own base -----------------


def test_a_batch_asks_the_tip_of_each_edited_items_own_base(repo):
    from ddflow.api import batch as B

    _filed(repo)
    assert run_cli(repo, "task", "add", "U", "--phase", "P", "--title", "u")[0] == 0
    _git(repo, "checkout", "-q", "-b", "develop")
    dev = _land(repo, "mine/dev.py")
    _git(repo, "checkout", "-q", "main")
    main = _git(repo, "rev-parse", "main")
    st = state(repo)
    st.items["T"].base = "develop"  # bound to another base, as a claim on a release line binds it
    entries = [{"id": "T", "body": "x"}, {"id": "U", "globs": ["a.py"]}, {"id": "P", "priority": 3}]
    written = B._written_for(repo, st, entries)
    assert written == {
        "develop": {"base": "develop", "sha": dev},
        "": {"base": "main", "sha": main},
    }
    # recorded per item: its own base's stamp, and none when the base moved since it was asked
    assert WA.stamp_for(written, st.items["T"]) == {"base": "develop", "sha": dev}
    assert WA.stamp_for(written, st.items["U"]) == {"base": "main", "sha": main}
    st.items["T"].base = "release"
    assert WA.stamp_for(written, st.items["T"]) == {}
    assert B._written_for(repo, st, [{"id": "P", "priority": 3}]) == {}  # no description edit
    assert B._written_for(repo, st, lambda _st: entries) == {}  # derived: never stamped


# --- review finding (roborev job 7603): the stamp of the review event, not of a later add ---


def test_the_same_definition_filed_again_later_does_not_move_the_start_of_the_measure(repo):
    """Two clones file one definition, the second after a commit touched its files. Nobody
    reviewed the task in between, so the measure still starts at the first filing's commit."""
    first = _filed(repo)
    _land(repo, "mine/b.py")
    later = _git(repo, "rev-parse", "HEAD")
    [added] = _data(repo, "task.added", "T")
    again = {**added, "written_at": {"base": "main", "sha": later}}
    EventLog(repo, "other-clone").append("task.added", "T", again)
    st = state(repo)
    assert not st.items["T"].contested
    assert st.items["T"].written_at == {"base": "main", "sha": first}
    f = _measure(repo)
    assert (f.how, f.since, f.touching, f.files) == ("recorded", first, 1, ("mine/b.py",))


def test_the_stamp_is_the_one_the_fold_left_on_the_item(repo):
    """Freshness does not work out again, by time, which write the fold kept: it reads the
    stamp the fold left on the item. A rewrite whose clock ran behind the filing's (two clones,
    skewed clocks) is applied after it by the fold, and the measure starts at its commit."""
    _filed(repo)
    moved = _land(repo, "mine/b.py")
    events = _events(repo)
    edit = Event(
        "task.updated", "T", {"body": "rewritten", "written_at": {"base": "main", "sha": moved}},
        "slow-clock", max(e.lamport for e in events) + 1, "2001-01-01T00:00:00Z",
    )  # fmt: skip
    log = [*events, edit]
    st = fold(sorted(log, key=Event.sort_key), strict=False)
    assert st.items["T"].body == "rewritten"
    f = FR.measure(repo, st, log, "T")
    assert f is not None and (f.how, f.since, f.touching) == ("recorded", moved, 0)


# --- review finding (roborev job 7604) ------------------------------------------------------


def test_the_ports_generated_for_other_release_lines_carry_the_stamp_of_the_filing(repo):
    """One description, filed once: the port tasks `task add --lines` generates record the
    commit it was written against, the same one as the task they port. Freshness then uses it
    only for an item bound to that base (the rule above); a port bound to its own line's
    branch keeps the lookup by time on that branch."""
    tip = _adopted(repo)
    _git(repo, "branch", "maint/1.x")
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write('\n[flow]\ncurrent_line = "2"\n[flow.lines]\n"1" = "maint/1.x"\n')
    code, out, err = run_cli(
        repo, "task", "add", "FIX", "--title", "fix", "--lines", "1,2", "--globs", "mine/*.py"
    )
    assert code == 0, (out, err)
    added = {e.subject: e.data for e in _events(repo) if e.kind == "task.added"}
    ports = [i for i in added if i.startswith("FIX@")]
    assert ports, sorted(added)
    want = {"base": "main", "sha": tip}
    assert all(added[i].get("written_at") == want for i in ["FIX", *ports]), added
    assert all(state(repo).items[i].written_at == want for i in ["FIX", *ports])


# --- review finding (roborev job 7607) ------------------------------------------------------


def _merged_into_t(repo: Path, globs: str):
    """An authored `task add` answered onto the existing task T (no new id is made)."""
    from ddflow import api as A
    from ddflow.api import _dedupe as DD

    out = A.task_add(
        repo, "T2", title="the same work in other words", globs=globs,
        answer=DD.Answer("merge_into", "T"), agent="a",
    )  # fmt: skip
    assert out.exit == 0 and out.data["extended"] == "T", out
    return out


def test_an_add_answered_onto_a_task_stamps_the_globs_it_widens(repo):
    """The add widens T's globs: a description edit, written against the tip of that moment.
    Freshness measures from it: what landed before is not drift, what lands after is."""
    _filed(repo)
    moved = _land(repo, "mine/b.py")
    out = _merged_into_t(repo, "mine/*.py,more/*.py")
    assert out.data["globs_added"] == ["more/*.py"]
    want = {"base": "main", "sha": moved}
    assert _data(repo, "record.extended", "T")[-1]["written_at"] == want
    assert state(repo).items["T"].written_at == want
    f = _measure(repo)
    assert (f.how, f.since, f.event, f.touching) == ("recorded", moved, "edit", 0)
    _land(repo, "more/c.py")
    after = _measure(repo)
    assert (after.since, after.touching, after.files) == (moved, 1, ("more/c.py",))


def test_an_add_answered_onto_a_task_that_widens_nothing_records_no_stamp(repo):
    """Text alone is appended beside the description, which stays as it was written."""
    tip = _filed(repo)
    _land(repo, "mine/b.py")
    _merged_into_t(repo, "mine/*.py")
    assert "written_at" not in _data(repo, "record.extended", "T")[-1]
    assert state(repo).items["T"].written_at == {"base": "main", "sha": tip}
    f = _measure(repo)
    assert (f.how, f.since, f.event, f.touching) == ("recorded", tip, "filed", 1)


def test_an_old_extension_that_widened_the_globs_without_a_stamp_is_measured_as_before(repo):
    """New reads old: such an event was never a review, and it is none now."""
    tip = _filed(repo)
    _land(repo, "mine/b.py")
    EventLog(repo, "old").append("record.extended", "T", {"text": "t", "globs": ["more/*.py"]})
    st = state(repo)
    assert st.items["T"].globs == ["mine/*.py", "more/*.py"]
    assert st.items["T"].written_at == {"base": "main", "sha": tip}
    f = _measure(repo)
    assert (f.how, f.since, f.event, f.touching) == ("recorded", tip, "filed", 1)


def test_a_phase_add_answered_onto_a_phase_stamps_the_globs_it_widens(repo):
    from ddflow import api as A
    from ddflow.api import _dedupe as DD

    _filed(repo)
    moved = _land(repo, "mine/b.py")
    out = A.phase_add(
        repo, "P2", title="the same phase again", globs="more/*.py",
        answer=DD.Answer("merge_into", "P"), agent="a",
    )  # fmt: skip
    assert out.exit == 0 and out.data["extended"] == "P", out
    want = {"base": "main", "sha": moved}
    assert _data(repo, "record.extended", "P")[-1]["written_at"] == want
    assert state(repo).items["P"].written_at == want


# --- review finding (rubber_duck round 3, agy-gemini-4-hydrogen-low) ------------------------


def test_an_edit_of_the_intent_alone_is_a_review_of_the_description(repo):
    """`intent` is a description field for the writer and the fold (`WA.DESCRIPTION`); freshness
    reads the same list, so the stamp the item shows is the one it is measured from."""
    _filed(repo)
    moved = _land(repo, "mine/b.py")
    stamp = {"base": "main", "sha": moved}
    EventLog(repo, "new").append(
        "task.updated", "T", {"intent": {"goal": "g"}, "written_at": stamp}
    )
    assert state(repo).items["T"].written_at == stamp
    f = _measure(repo)
    assert (f.how, f.since, f.event, f.touching) == ("recorded", moved, "edit", 0)


# --- review finding (roborev job 7613) ------------------------------------------------------


def test_the_same_definition_filed_again_at_the_same_instant_does_not_move_the_start(repo):
    """Merged logs, or a coarse clock: the second filing carries the first one's time and a
    later commit. The filing that is the review is the first, as the fold has it."""
    first = _filed(repo)
    later = _land(repo, "mine/b.py")
    events = _events(repo)
    [added] = [e for e in events if e.kind == "task.added" and e.subject == "T"]
    twin = dataclasses.replace(
        added,
        agent="other-clone",
        lamport=added.lamport + 1000,
        data={**added.data, "written_at": {"base": "main", "sha": later}},
    )
    events = [*events, twin]
    st = fold(events, strict=False)
    assert st.items["T"].written_at == {"base": "main", "sha": first}
    f = FR.measure(repo, st, events, "T")
    assert f is not None
    assert (f.how, f.since, f.touching, f.files) == ("recorded", first, 1, ("mine/b.py",))


# --- review findings (roborev job 7616) -----------------------------------------------------


def test_among_rewrites_that_tie_but_for_their_id_freshness_reads_the_one_the_fold_keeps(repo):
    """Two clones under one identity: the same instant, lamport and agent, another event id.
    The fold applies them in `Event.sort_key` order (the id last); freshness reads the stamp of
    the rewrite the fold applied last, in whatever order the events are handed over."""
    _filed(repo)
    one = _land(repo, "mine/b.py")
    two = _land(repo, "mine/c.py")
    events = _events(repo)
    n = max(e.lamport for e in events) + 1
    twins = [
        Event("task.updated", "T", {"body": text, "written_at": {"base": "main", "sha": sha}},
              "clone", n, "2098-01-01T00:00:00Z")
        for text, sha in (("first wording", one), ("second wording", two))
    ]  # fmt: skip
    assert twins[0].sort_key()[:2] == twins[1].sort_key()[:2]
    for order in (twins, twins[::-1]):
        log = [*events, *order]
        st = fold(sorted(log, key=Event.sort_key), strict=False)
        kept = st.items["T"].written_at["sha"]
        assert kept == max(twins, key=Event.sort_key).data["written_at"]["sha"]
        f = FR.measure(repo, st, log, "T")
        assert f is not None and (f.how, f.since, f.event) == ("recorded", kept, "edit")


def test_an_add_answered_onto_an_item_asks_the_tip_of_that_items_own_base(repo):
    """The item an answer extends may be bound to another base: its globs are widened against
    that branch, so that branch's tip is the stamp. Asked before the lock for the item the
    answer names; under the lock it is used only while the item still has that base."""
    from ddflow.api import _dedupe as DD
    from ddflow.api.items import _add as ADD

    _filed(repo)
    _git(repo, "checkout", "-q", "-b", "develop")
    dev = _land(repo, "mine/dev.py")
    _git(repo, "checkout", "-q", "main")
    default = WA.stamp(repo)
    st = state(repo)
    st.items["T"].base = "develop"  # as a claim on a release line binds it
    stamps = ADD._stamps_onto(repo, st, DD.Answer("merge_into", "T"), default)
    assert stamps == {"": default, "develop": {"base": "develop", "sha": dev}}
    assert WA.stamp_for(stamps, st.items.get("T")) == {"base": "develop", "sha": dev}
    assert WA.stamp_for(stamps, st.items.get("P")) == default
    st.items["T"].base = "release"  # moved since git was asked: nothing is claimed
    assert WA.stamp_for(stamps, st.items.get("T")) == {}
    # no answer, or one that names no item: only the default branch is asked
    assert ADD._stamps_onto(repo, st, None, default) == {"": default}
    assert ADD._stamps_onto(repo, st, DD.Answer("new"), default) == {"": default}
    assert WA.stamp_for({}, st.items.get("nobody")) == {}


# --- review finding (roborev job 7619) ------------------------------------------------------


def test_a_rewrite_at_the_very_instant_of_the_filing_is_the_review(repo):
    """Merged logs, or a coarse clock: the rewrite carries the filing's time and comes after it
    in the fold. The fold keeps its body and its stamp, and freshness measures from it."""
    _filed(repo)
    moved = _land(repo, "mine/b.py")
    events = _events(repo)
    [added] = [e for e in events if e.kind == "task.added" and e.subject == "T"]
    edit = Event(
        "task.updated", "T", {"body": "rewritten", "written_at": {"base": "main", "sha": moved}},
        added.agent, max(e.lamport for e in events) + 1, added.ts,
    )  # fmt: skip
    for log in ([*events, edit], [edit, *events]):
        st = fold(sorted(log, key=Event.sort_key), strict=False)
        assert st.items["T"].written_at == {"base": "main", "sha": moved}
        f = FR.measure(repo, st, log, "T")
        assert f is not None
        assert (f.how, f.since, f.event, f.touching) == ("recorded", moved, "edit", 0)


# --- review finding (roborev job 7621) ------------------------------------------------------


def test_a_rewrite_the_fold_applies_before_the_filing_of_its_instant_is_no_review(repo):
    """Same instant, but the update sorts BEFORE the add: the fold keeps the filing's words and
    stamp, and the measure starts there."""
    first = _filed(repo)
    moved = _land(repo, "mine/b.py")
    events = _events(repo)
    [added] = [e for e in events if e.kind == "task.added" and e.subject == "T"]
    early = Event(
        "task.updated", "T", {"body": "rewritten", "written_at": {"base": "main", "sha": moved}},
        added.agent, added.lamport - 1, added.ts,
    )  # fmt: skip
    assert early.sort_key() < added.sort_key()
    log = [*events, early]
    st = fold(sorted(log, key=Event.sort_key), strict=False)
    assert st.items["T"].body == "describes mine/a.py"
    assert st.items["T"].written_at == {"base": "main", "sha": first}
    f = FR.measure(repo, st, log, "T")
    assert f is not None
    assert (f.how, f.since, f.touching, f.files) == ("recorded", first, 1, ("mine/b.py",))


# --- bug hunt: unavailable treated as clean -------------------------------------------------


def test_a_recorded_commit_this_clone_does_not_have_falls_back_to_the_lookup_by_time(repo):
    """Another clone stamped its own tip (not pushed yet, or rewritten away since): here the
    commit does not resolve. Measuring from it lists nothing and so claimed nothing at all,
    which reads as "no drift". The measure is the lookup by time, as before the stamp."""
    _filed(repo)
    _land(repo, "mine/b.py")
    gone = {"base": "main", "sha": "d" * 40}
    EventLog(repo, "other-clone").append("task.updated", "T", {"body": "x", "written_at": gone})
    assert state(repo).items["T"].written_at == gone
    f = _measure(repo)
    assert (f.how, f.detail, f.touching, f.files) == ("edit", "", 1, ("mine/b.py",))
    assert f.since and f.since != gone["sha"] and f.drifted


# --- review findings (roborev job 7635) -----------------------------------------------------


def test_a_base_rewound_behind_the_recorded_commit_is_drift(repo):
    """The task was written against B; the base was then put back to A. `B..A` holds no commit,
    so a measure one way claims no drift although the files are no longer the ones described.
    For a recorded commit the measure also counts what only the recorded side holds."""
    _adopted(repo)
    behind = _git(repo, "rev-parse", "HEAD")
    _land(repo, "mine/b.py")
    assert run_cli(repo, "phase", "add", "P", "--title", "phase")[0] == 0
    assert run_cli(
        repo, "task", "add", "T", "--phase", "P", "--title", "t", "--globs", "mine/*.py"
    )[0] == 0  # fmt: skip
    assert _measure(repo).touching == 0
    _git(repo, "update-ref", "refs/heads/main", behind)
    f = _measure(repo)
    assert (f.how, f.touching, f.files) == ("recorded", 1, ("mine/b.py",))
    assert f.drifted


def test_the_definition_added_again_after_a_rewrite_brings_its_own_stamp(repo):
    """add at S1, rewrite at S3, the identical add again (another clone, on S2) folded last:
    the fold re-applies the add's words, so the stamp is that add's and not the rewrite's."""
    first = _filed(repo)
    events = _events(repo)
    [added] = [e for e in events if e.kind == "task.added" and e.subject == "T"]
    n = max(e.lamport for e in events)
    s2, s3 = "b" * 40, "c" * 40
    edit = Event("task.updated", "T", {"body": "rewritten", "written_at": {"base": "main", "sha": s3}},
                 "a", n + 1, "2098-01-01T00:00:00Z")  # fmt: skip
    twin = dataclasses.replace(
        added, agent="other-clone", lamport=n + 2, ts="2098-01-02T00:00:00Z",
        data={**added.data, "written_at": {"base": "main", "sha": s2}},
    )  # fmt: skip
    it = fold(sorted([*events, edit], key=Event.sort_key), strict=False).items["T"]
    assert (it.body, it.written_at["sha"], it.written_by) == ("rewritten", s3, "edit")
    it = fold(sorted([*events, edit, twin], key=Event.sort_key), strict=False).items["T"]
    assert it.body == "describes mine/a.py"
    assert (it.written_at["sha"], it.written_by) == (s2, "filed")
    # with no rewrite in between, the first filing's stamp stays (job 7603)
    it = fold(sorted([*events, twin], key=Event.sort_key), strict=False).items["T"]
    assert (it.written_at["sha"], it.written_by) == (first, "filed")


# --- review finding (roborev job 7637) ------------------------------------------------------


def test_a_stamped_twin_of_an_unstamped_filing_does_not_move_the_start(repo):
    """The first filing recorded no commit (an older ddflow): it is measured by its time. The
    same definition filed again later with a stamp is no review, and that stays so."""
    tip = _adopted(repo)
    log = EventLog(repo, "old")
    log.append("phase.added", "P", {"title": "phase"})
    data = {"title": "t", "parent": "P", "globs": ["mine/*.py"], "body": ""}
    log.append("task.added", "T", data)
    later = _land(repo, "mine/b.py")
    twin = {**data, "written_at": {"base": "main", "sha": later}}
    EventLog(repo, "other-clone").append("task.added", "T", twin)
    it = state(repo).items["T"]
    assert not it.contested and (it.written_at, it.written_by) == ({}, "filed")
    f = _measure(repo)
    assert (f.how, f.since, f.touching, f.files) == ("filed", tip, 1, ("mine/b.py",))


# --- review finding (roborev job 7643) ------------------------------------------------------


def test_the_lookup_by_time_starts_at_the_write_the_fold_kept(repo):
    """The write the fold kept recorded no commit (an older ddflow), and an earlier write's
    clock ran far ahead. The lookup by time starts at the kept write's time, not at the
    wall-clock newest one, which would hide the commit that landed after the kept words.
    All three times lie after the filing, which is made now (B2d61dd7178)."""
    tip = _filed(repo)
    events = _events(repo)
    n = max(e.lamport for e in events)
    ahead = Event("task.updated", "T", {"body": "one", "written_at": {"base": "main", "sha": tip}},
                  "fast-clock", n + 1, "2099-06-01T00:00:00Z")  # fmt: skip
    kept = Event("task.updated", "T", {"body": "two"}, "old", n + 2, "2097-01-01T00:00:00Z")
    _land(repo, "mine/b.py", date="2098-01-01T00:00:00+0000")
    log = [*events, ahead, kept]
    st = fold(sorted(log, key=Event.sort_key), strict=False)
    it = st.items["T"]
    assert (it.body, it.written_at, it.written_by) == ("two", {}, "edit")
    f = FR.measure(repo, st, log, "T")
    assert f is not None
    assert (f.how, f.since, f.touching, f.files) == ("edit", tip, 1, ("mine/b.py",))
