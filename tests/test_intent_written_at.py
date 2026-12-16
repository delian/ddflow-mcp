"""What an item was written against (INT-written-at): the base branch and its tip, recorded by
the writer on an add and on an edit of the body or globs, so freshness measures from a
recorded commit and not from a lookup by time.

A real repository throughout: the stamp is a statement about git."""

from __future__ import annotations

import dataclasses
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import state_as_reader as state

from ddflow.core.events import Event
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as APV
from ddflow.services import freshness as FR
from ddflow.services.intent import written_at as WA

#: A commit date no filing time can reach: such a commit is after the item, whatever the clock.
LATER = "2099-01-01T00:00:00+0000"


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *APV.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


def _git(root: Path, *args: str, date: str = "") -> str:
    env = {**os.environ, **({"GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date} if date else {})}
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def _land(repo: Path, rel: str, text: str = "x\n", date: str = LATER) -> str:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text)
    _git(repo, "add", rel)
    _git(repo, "commit", "-qm", f"base touches {rel}", date=date)
    return _git(repo, "rev-parse", "HEAD")


def _adopted(repo: Path) -> str:
    """An adopted project with one committed file; the tip of main."""
    run_cli(repo, "init")
    (repo / "mine").mkdir()
    (repo / "mine" / "a.py").write_text("a\n")
    (repo / ".gitignore").write_text(".ddflow/local/\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    return _git(repo, "rev-parse", "HEAD")


def _filed(repo: Path) -> str:
    """Phase P and task T (globs mine/*.py) filed on the tip that is returned."""
    tip = _adopted(repo)
    assert run_cli(repo, "phase", "add", "P", "--title", "phase")[0] == 0
    code, out, err = run_cli(
        repo, "task", "add", "T", "--phase", "P", "--title", "task", "--globs", "mine/*.py",
        "--body", "describes mine/a.py",
    )  # fmt: skip
    assert code == 0, (out, err)
    return tip


def _events(repo: Path) -> list[Event]:
    return EventLog(repo, "reader").read_all()


def _data(repo: Path, kind: str, subject: str) -> list[dict]:
    return [e.data for e in _events(repo) if e.kind == kind and e.subject == subject]


def _measure(repo: Path, item: str = "T") -> FR.Freshness:
    got = FR.measure(repo, state(repo), _events(repo), item)
    assert got is not None
    return got


# --- the writer ---------------------------------------------------------------------------


def test_a_task_and_a_phase_record_the_base_and_its_tip_when_they_are_added(repo):
    tip = _filed(repo)
    want = {"base": "main", "sha": tip}
    assert _data(repo, "phase.added", "P")[0]["written_at"] == want
    assert _data(repo, "task.added", "T")[0]["written_at"] == want
    st = state(repo)
    assert st.items["P"].written_at == want and st.items["T"].written_at == want


def test_an_edit_of_the_body_or_the_globs_records_the_tip_of_that_moment(repo):
    _filed(repo)
    moved = _land(repo, "mine/b.py")
    assert run_cli(repo, "update", "T", "--body", "rewritten against today's code")[0] == 0
    assert _data(repo, "task.updated", "T")[-1]["written_at"] == {"base": "main", "sha": moved}
    again = _land(repo, "mine/c.py")
    assert run_cli(repo, "update", "T", "--add-globs", "other/*.py")[0] == 0
    assert _data(repo, "task.updated", "T")[-1]["written_at"] == {"base": "main", "sha": again}
    assert state(repo).items["T"].written_at == {"base": "main", "sha": again}


def test_an_edit_that_changes_no_description_records_no_stamp_and_keeps_the_items(repo):
    tip = _filed(repo)
    _land(repo, "mine/b.py")
    assert run_cli(repo, "update", "T", "--priority", "7", "--add-tags", "x")[0] == 0
    assert "written_at" not in _data(repo, "task.updated", "T")[-1]
    assert state(repo).items["T"].written_at == {"base": "main", "sha": tip}


def test_the_answer_of_an_update_names_the_fields_the_caller_changed_not_the_stamp(repo):
    _filed(repo)
    code, out, err = run_cli(repo, "--json", "update", "T", "--body", "new")
    assert code == 0, (out, err)
    assert "written_at" not in out


def test_no_surface_takes_the_stamp_as_a_parameter(repo):
    _adopted(repo)
    for verb in (("task", "add"), ("phase", "add"), ("update",)):
        _, out, _ = run_cli(repo, *verb, "--help")
        assert out and "--written" not in out and "written_at" not in out, verb


def test_a_git_failure_records_nothing_and_the_add_still_succeeds(tmp_path):
    """Not a repository: the base does not resolve, so no stamp is claimed."""
    assert WA.stamp(tmp_path) == {}
    assert WA.stamp(tmp_path, "no-such-branch") == {}


def test_a_base_that_does_not_resolve_records_nothing(repo):
    _adopted(repo)
    assert WA.stamp(repo, "no-such-branch") == {}
    assert WA.stamp(repo, "main") == {"base": "main", "sha": _git(repo, "rev-parse", "main")}


def test_the_stamp_of_a_malformed_payload_is_nothing():
    good = {"base": "main", "sha": "a" * 40}
    assert WA.of({"written_at": good}) == good
    for bad in (None, "x", [], {"base": "main"}, {"sha": "a" * 40}, {"base": "", "sha": "a" * 40},
                {"base": "main", "sha": "not a sha"}, {"base": 1, "sha": "a" * 40}):  # fmt: skip
        assert WA.of({"written_at": bad}) == {}, bad
    assert WA.of({}) == {}


def test_only_a_description_edit_is_stamped():
    stamp = {"base": "main", "sha": "a" * 40}
    assert WA.stamped({"body": "x"}, stamp)["written_at"] == stamp
    assert WA.stamped({"globs": ["a.py"], "tags": ["t"]}, stamp)["written_at"] == stamp
    assert WA.stamped({"intent": {"why": "x"}}, stamp)["written_at"] == stamp
    assert "written_at" not in WA.stamped({"priority": 3, "tags": ["t"]}, stamp)
    assert "written_at" not in WA.stamped({"body": "x"}, {})
    fields = {"body": "x"}
    WA.stamped(fields, stamp)
    assert fields == {"body": "x"}  # the caller's fields are what it reports: left alone


# --- the fold -----------------------------------------------------------------------------


def _ev(kind: str, subject: str, n: int, **data) -> Event:
    return Event(kind, subject, data, "a", n, f"2026-01-0{n}T00:00:00Z")


def test_an_old_event_without_the_stamp_folds_as_it_always_did():
    """New reads old: no stamp in the log, none on the item, and nothing else differs."""
    old = fold([_ev("task.added", "T", 1, title="t", body="b", globs=["a.py"])])
    assert old.items["T"].written_at == {}
    new = fold(
        [_ev("task.added", "T", 1, title="t", body="b", globs=["a.py"],
             written_at={"base": "main", "sha": "a" * 40})]
    )  # fmt: skip
    a, b = dataclasses.asdict(old.items["T"]), dataclasses.asdict(new.items["T"])
    assert b.pop("written_at") == {"base": "main", "sha": "a" * 40} and not a.pop("written_at")
    assert a == b  # old reads new: the stamp is one more key; every field an old reader has agrees


def test_a_later_description_edit_without_a_stamp_clears_the_one_on_the_item():
    """An older ddflow (or a route that does not stamp) rewrote the body: the recorded commit is
    no longer what the description was written against, so it must not be measured from."""
    stamp = {"base": "main", "sha": "a" * 40}
    st = fold(
        [
            _ev("task.added", "T", 1, title="t", body="b", written_at=stamp),
            _ev("task.updated", "T", 2, priority=4),
        ]
    )
    assert st.items["T"].written_at == stamp
    st = fold(
        [
            _ev("task.added", "T", 1, title="t", body="b", written_at=stamp),
            _ev("task.updated", "T", 2, body="rewritten"),
        ]
    )
    assert st.items["T"].written_at == {}


def test_a_stamp_that_is_not_one_is_ignored_by_the_fold():
    st = fold([_ev("task.added", "T", 1, title="t", written_at={"base": "main", "sha": "zz"})])
    assert st.items["T"].written_at == {}


def test_the_same_definition_filed_on_two_tips_is_not_a_contest():
    """Two clones file the same item; only the tip each stood on differs. Nothing would be lost,
    so it is not contested (as it was not before the stamp existed)."""
    d = {"title": "t", "body": "b"}
    st = fold(
        [
            _ev("task.added", "T", 1, **d, written_at={"base": "main", "sha": "a" * 40}),
            _ev("task.added", "T", 2, **d, written_at={"base": "main", "sha": "b" * 40}),
        ]
    )
    assert not st.items["T"].contested
    st = fold([_ev("task.added", "T", 1, **d), _ev("task.added", "T", 2, title="other", body="b")])
    assert st.items["T"].contested  # a different definition still is


# --- freshness ----------------------------------------------------------------------------


def test_freshness_measures_from_the_recorded_commit(repo):
    tip = _filed(repo)
    _land(repo, "mine/b.py")
    f = _measure(repo)
    assert (f.how, f.since, f.touching) == ("recorded", tip, 1)
    assert f.files == ("mine/b.py",)


def test_a_rewritten_history_still_measures_from_the_recorded_commit(repo):
    """The time lookup asks git for the newest commit of the base before the filing. After a
    rewrite that is some other commit: here the rewritten tip is dated after the filing, so the
    lookup lands on an older commit and the start of the measure has moved without a word."""
    tip = _filed(repo)
    _git(repo, "commit", "-q", "--amend", "--no-edit", "--allow-empty", date=LATER)
    assert _git(repo, "rev-parse", "HEAD") != tip
    _land(repo, "mine/b.py")
    f = _measure(repo)
    assert (f.how, f.since) == ("recorded", tip)
    assert "mine/b.py" in f.files and f.drifted
    # the same log as an older ddflow wrote it, without the stamp: the lookup by time moved
    blind = [dataclasses.replace(e, data={k: v for k, v in e.data.items() if k != "written_at"})
             for e in _events(repo)]  # fmt: skip
    old = FR.measure(repo, fold(blind, strict=False), blind, "T")
    assert old is not None and old.how == "filed"
    assert old.since and old.since != tip


def test_an_item_filed_without_a_stamp_is_measured_as_before(repo):
    """New reads old, end to end: the lookup by time, `how` as it was."""
    tip = _adopted(repo)
    log = EventLog(repo, "old")
    log.append("phase.added", "P", {"title": "phase"})
    log.append("task.added", "T", {"title": "t", "parent": "P", "globs": ["mine/*.py"], "body": ""})
    _land(repo, "mine/b.py")
    f = _measure(repo)
    assert (f.how, f.since, f.touching) == ("filed", tip, 1)


def test_a_stamped_edit_moves_the_measure_to_its_commit(repo):
    _filed(repo)
    moved = _land(repo, "mine/b.py")
    assert run_cli(repo, "update", "T", "--body", "rewritten")[0] == 0
    f = _measure(repo)
    assert (f.how, f.since, f.touching, f.drifted) == ("recorded", moved, 0, False)
    _land(repo, "mine/c.py")
    assert _measure(repo).touching == 1


def test_a_fresh_tag_newer_than_the_stamp_still_wins(repo):
    _filed(repo)
    confirmed = _land(repo, "mine/b.py")
    assert run_cli(repo, "update", "T", "--add-tags", f"fresh:{confirmed}")[0] == 0
    f = _measure(repo)
    assert (f.how, f.since, f.touching) == ("tag", confirmed, 0)


def test_the_text_says_filed_or_reviewed_for_a_recorded_stamp():
    base = {"item": "T", "base": "main", "since": "abc", "tip": "f" * 40, "touching": 3,
            "files": ("a.py",), "commits": 5, "how": "recorded"}  # fmt: skip
    filed = FR.text_of(FR.Freshness(**base, event="filed"), warn=1, block=0)[1]
    edited = FR.text_of(FR.Freshness(**base, event="edit"), warn=1, block=0)[1]
    assert "since it was filed" in filed and "since it was last reviewed" in edited


def test_the_claim_of_a_drifted_stamped_task_says_so(repo):
    _filed(repo)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text("[freshness]\nwarn_commits = 1\n")
    _land(repo, "mine/b.py")
    code, out, err = run_cli(repo, "claim", "T")
    assert code == 0 and "DRIFTED since it was filed" in out, (out, err)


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
    assert B._stamp_of(written, st.items["T"]) == {"base": "develop", "sha": dev}
    assert B._stamp_of(written, st.items["U"]) == {"base": "main", "sha": main}
    st.items["T"].base = "release"
    assert B._stamp_of(written, st.items["T"]) == {}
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
    assert ADD._stamp_onto(stamps, st, "T") == {"base": "develop", "sha": dev}
    assert ADD._stamp_onto(stamps, st, "P") == default
    st.items["T"].base = "release"  # moved since git was asked: nothing is claimed
    assert ADD._stamp_onto(stamps, st, "T") == {}
    # no answer, or one that names no item: only the default branch is asked
    assert ADD._stamps_onto(repo, st, None, default) == {"": default}
    assert ADD._stamps_onto(repo, st, DD.Answer("new"), default) == {"": default}
    assert ADD._stamp_onto({}, st, "nobody") == {}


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
