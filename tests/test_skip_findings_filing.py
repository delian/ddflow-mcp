"""D-skip-at-round-cap-default: every AUTOMATIC skip of a failed review gate (a standing
rule's answer, recorded `via = policy`) moves its open findings into the queue: one bug per
confirmed finding nobody fixed or filed, one task per group of untriaged findings, each
deduplicated and linked to the gate-skip re-run task. A person's own skip files nothing."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from approvals_policy_support import _a_person_fixture, open_window  # noqa: F401
from conftest import run_cli

from ddflow.api.gates import skip_findings as SKF
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog

GATE = "critic"


def _state(repo):
    return fold(EventLog(repo, "bot").read_all(), strict=False)


def _f(n, severity="MEDIUM"):
    return {"digest": f"d{n:04d}", "title": f"finding {n}", "severity": severity,
            "location": f"a.py:{n}"}  # fmt: skip


def _round(log, findings):
    log.append(
        "gate.failed",
        "T1",
        {
            "gate": GATE,
            "reason": "review found issues",
            "evidence": {
                "review_kind": "full",
                "status": "REVIEWED",
                "reviewed_head": "h" * 40,
                "chunk_findings": list(findings),
            },
        },
    )


def _triage(log, f, verdict, probe="tests/test_x.py::test_x"):
    log.append("review.triaged", "T1", {"gate": GATE, "digest": f["digest"], "verdict": verdict,
               "probe": probe, "finding": 1, "severity": f["severity"], "title": f["title"]})  # fmt: skip


@pytest.fixture(name="proj")
def _proj_fixture(repo):
    """T1's critic: three unavailable runs (so `skip_after_unavailable` answers), then a
    failed round with one confirmed-but-unfixed finding, one refuted, two untriaged."""
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "t.py")[0] == 0
    for _ in range(3):
        assert run_cli(repo, "gate", "record", "T1", GATE, "--outcome", "unavailable",
                       "--reason", "reviewer down")[0] == 0  # fmt: skip
    log = EventLog(repo, "reviewer")
    found = [_f(1, "HIGH"), _f(2), _f(3), _f(4)]
    _round(log, found)
    _triage(log, found[0], "confirmed", probe="real: a.py:1 drops the lock")
    _triage(log, found[1], "refuted")
    cfgfile = repo / ".ddflow" / "config.toml"
    cfgfile.write_text(
        cfgfile.read_text() + '\n[approvals]\npolicy = ["skip_after_unavailable"]\n'
        "policy_max_uses = 5\n"
    )
    open_window(repo)
    return repo


def _filed_bugs(st):
    return {
        b: bug
        for b, bug in st.bugs.items()
        if any(t.startswith("review-finding:") for t in bug.tags)
    }


def _filed_tasks(st):
    return {
        i: it
        for i, it in st.items.items()
        if not it.removed and any(t.startswith("review-untriaged:") for t in it.tags)
    }


def _related(st, rid):
    links = st.links.get(rid)
    return (
        {e["target"] for e in links.link_entries.values() if e["relation"] == "related"}
        if links
        else set()
    )


def test_an_automatic_skip_files_a_bug_per_unfixed_finding_and_a_task_per_untriaged_group(proj):
    code, out, err = run_cli(proj, "gate", "skip", "T1", GATE, "--reason", "reviewer down x3",
                             agent="bot")  # fmt: skip
    assert code == 0, (out, err)
    st = _state(proj)
    gskip = [i for i, it in st.items.items() if it.followup_of == "T1" and not it.removed]
    assert len(gskip) == 1, gskip
    bugs = _filed_bugs(st)
    assert len(bugs) == 1, bugs
    ((bid, bug),) = bugs.items()
    assert bid == SKF.finding_bug_id("T1", GATE, "d0001")
    assert any(t.startswith("review-finding:") for t in bug.tags) and bug.severity == "high"
    assert gskip[0] in _related(st, bid)
    tasks = _filed_tasks(st)
    assert len(tasks) == 1, tasks
    ((tid, task),) = tasks.items()
    assert "#3" in task.body or "finding 3" in task.body
    assert "finding 4" in task.body
    assert gskip[0] in _related(st, tid)
    assert "filed the findings" in out + err


def test_filing_twice_files_nothing_new(proj):
    assert run_cli(proj, "gate", "skip", "T1", GATE, "--reason", "r", agent="bot")[0] == 0
    before = _state(proj)
    note = SKF.file_after_policy_skip(proj, Config.load(proj), "T1", GATE, agent="bot")
    after = _state(proj)
    assert set(_filed_bugs(after)) == set(_filed_bugs(before))
    assert set(_filed_tasks(after)) == set(_filed_tasks(before))
    assert "already" in note


def test_a_person_skip_files_nothing(proj):
    assert run_cli(proj, "gate", "skip", "T1", GATE, "--reason", "my call")[0] == 0
    st = _state(proj)
    assert not _filed_bugs(st) and not _filed_tasks(st)


def test_a_finding_already_filed_is_not_filed_again(proj):
    assert run_cli(proj, "task", "add", "FOLLOW1", "--title", "follow up", "--globs", "f.py",
                   "--new")[0] == 0  # fmt: skip
    log = EventLog(proj, "reviewer")
    _triage(log, _f(1, "HIGH"), "confirmed", probe="filed as FOLLOW1")
    assert run_cli(proj, "gate", "skip", "T1", GATE, "--reason", "r", agent="bot")[0] == 0
    assert not _filed_bugs(_state(proj))


def test_filing_the_same_finding_twice_lands_on_one_bug(proj):
    """Two skips racing past the tag check name the SAME bug id: a re-report merges into the
    one record, so the finding is never two bugs."""
    st = _state(proj)
    cfg = Config.load(proj)
    row = next(r for r in SKF.RD.classify_findings(st, cfg, st.items["T1"], GATE)
               if r.state == SKF.RD.OPEN)  # fmt: skip
    first = SKF._file_bug(proj, "T1", GATE, row, "", "bot")
    second = SKF._file_bug(proj, "T1", GATE, row, "", "bot")
    assert first[0] and first == second
    assert len(_filed_bugs(_state(proj))) == 1


def test_a_filing_that_fails_is_named_never_dropped(proj, monkeypatch):
    from ddflow.core import outcome as O

    monkeypatch.setattr(SKF, "bug_found", lambda *a, **k: O.refused("bug.found", "log busy"))
    note = SKF.file_after_policy_skip(proj, Config.load(proj), "T1", GATE, agent="bot")
    assert "COULD NOT FILE" in note and "log busy" in note


def test_a_finished_triage_task_does_not_hold_findings_still_untriaged(proj):
    """The generated task was closed while its findings stayed untriaged: the next automatic
    skip files a LIVE task again instead of reporting them 'already filed'."""
    assert run_cli(proj, "gate", "skip", "T1", GATE, "--reason", "r", agent="bot")[0] == 0
    (first,) = _filed_tasks(_state(proj))
    EventLog(proj, "bot").append("item.completed", first, {"sha": "0" * 40})
    note = SKF.file_after_policy_skip(proj, Config.load(proj), "T1", GATE, agent="bot")
    live = [i for i, it in _filed_tasks(_state(proj)).items() if not it.terminal]
    assert len(live) == 1 and live[0] != first, (live, note)
    assert live[0] in note


@pytest.mark.parametrize("close", ["bug.invalid", "bug.fixed"])
def test_a_closed_finding_bug_is_refiled_live_never_merged_into_it(proj, close):
    """The filed bug was closed (invalid or fixed) while the finding stays confirmed and open:
    the next automatic skip files a live bug under a fresh id, linked to the re-run task,
    instead of re-reporting the closed one or calling it already filed."""
    assert run_cli(proj, "gate", "skip", "T1", GATE, "--reason", "r", agent="bot")[0] == 0
    (first,) = _filed_bugs(_state(proj))
    data = {"reason": "not a bug"} if close == "bug.invalid" else {"regression_test": "t::t"}
    EventLog(proj, "bot").append(close, first, data)
    note = SKF.file_after_policy_skip(proj, Config.load(proj), "T1", GATE, agent="bot")
    st = _state(proj)
    live = [b for b, bug in _filed_bugs(st).items() if bug.open]
    assert len(live) == 1 and live[0] != first, (live, note)
    assert live[0] in note and "already filed: B" not in note
    gskip = [i for i, it in st.items.items() if it.followup_of == "T1" and not it.removed]
    assert gskip and gskip[0] in _related(st, live[0])


def test_findings_that_cannot_be_read_back_are_named_never_silent(proj):
    """An automatic skip whose findings cannot be read back leaves debt nobody filed: the
    note says so instead of reading as "nothing to file"."""
    EventLog(proj, "reviewer").append(
        "gate.failed", "T1", {"gate": GATE, "reason": "review found issues",
                              "evidence": {"review_kind": "full", "chunk_findings": "garbled"}},
    )  # fmt: skip
    note = SKF.file_after_policy_skip(proj, Config.load(proj), "T1", GATE, agent="bot")
    assert "COULD NOT FILE" in note and "cannot be read back" in note
    assert not _filed_bugs(_state(proj))


def test_a_retry_threshold_skip_files_the_findings_too(proj):
    """`auto-after-retries` answers as a standing rule (`via = policy`), so its automatic
    skip files the open findings like any other."""
    cfgfile = proj / ".ddflow" / "config.toml"
    cfgfile.write_text(
        cfgfile.read_text().replace('policy = ["skip_after_unavailable"]', "policy = []")
        + "auto_approve_after_retries = 1\n"
    )
    first = run_cli(proj, "gate", "skip", "T1", GATE, "--reason", "r", agent="bot")
    assert first[0] == 3, first  # refused once: the operator was asked and did not answer
    code, out, err = run_cli(proj, "gate", "skip", "T1", GATE, "--reason", "r", agent="bot")
    assert code == 0, (out, err)
    run = [r for r in _state(proj).items["T1"].runs_of(GATE) if r.outcome == "skipped"][-1]
    assert run.evidence["approval"]["approved_by"] == "policy:auto-after-retries"
    assert len(_filed_bugs(_state(proj))) == 1 and len(_filed_tasks(_state(proj))) == 1
