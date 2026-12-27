"""`plan request`'s `feature` section (PR-feature-evidence): for the phase a request matches, all
its tasks, what each waits for, what can start, the decisions they cite, and what the repository
says about the finished ones. A commit is evidence that something landed, never that it works.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_plan_request_pack as T

from ddflow.adapters import git as G
from ddflow.infra.log import EventLog

_pack, _section, _task = T._pack, T._section, T._task
QUESTION = "does the MCP server support a soft and a hard upgrade and restart"
FOUND = "recorded done, landing evidence found"
NO_COMMIT = "recorded done, no commit recorded"
OFF_BASE = "recorded done, commit not on base"
REVERTED = "recorded done, later reverted"
NO_FILES = "recorded done, commit changed none of its files"
MOVED = "recorded done, path later removed or renamed"
NOT_CHECKED = "recorded done, not checked"


def _git(repo: Path, *args: str) -> str:
    who = (
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "-c",
        "core.hooksPath=/dev/null",
    )
    return G.run(repo, *who, *args, check=True).out


def _commit(repo: Path, path: str, text: str = "x\n") -> str:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)
    _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", f"add {path}")
    return _git(repo, "rev-parse", "HEAD")


def _done(log: EventLog, iid: str, sha: str = "", **data) -> None:
    _task(log, iid, f"Part {iid} of it", parent="P-soft", **data)
    log.append("item.completed", iid, {"sha": sha} if sha else {})


@pytest.fixture
def feature(repo):
    """The operator's question of 2026-12-24 in small: a matched phase, with two open tasks that
    share no word with the question and one of them blocked from another phase."""
    log = EventLog(repo, "agent-test")
    log.append("phase.added", "P-soft", {"title": "MCP server: soft and hard upgrade and restart"})
    log.append("phase.added", "P-tools", {"title": "Fewer tools"})
    _task(
        log, "SU-swap", "Soft upgrade: restart the MCP server under a live client", parent="P-soft"
    )
    _task(log, "UPG-on-request", "Requested changes work in every mode", parent="P-soft",
          body="D-flow-r3: always possible when asked for.")  # fmt: skip
    _task(log, "MTD-call", "Two tools instead of many", parent="P-tools", needs=["PM-call"])
    _task(log, "PM-call", "Measure the tools", parent="P-tools")
    _task(log, "SU-facade-mode", "Facade", parent="P-soft", needs=["MTD-call"])
    _task(log, "SU-e2e-test", "The whole swap", parent="P-soft", needs=["SU-facade-mode"])
    log.append(
        "decision.recorded", "D-flow-r3", {"title": "Always possible on request", "decision": "yes"}
    )
    log.append("decision.recorded", "D-other", {"title": "Unrelated", "decision": "yes"})
    return repo


def _feature(repo, **kw):
    out = _pack(repo, QUESTION, sections="feature", **kw)
    assert out.data is not None, out
    return _section(out, "feature"), out


def _row(sec, iid):
    return next(r for r in sec["rows"] if r["id"] == iid)


def test_the_upgrade_question_finds_the_tasks_that_share_no_word_with_it(feature):
    sec, out = _feature(feature)
    assert sec["phase"] == "P-soft"
    assert {"UPG-on-request", "SU-facade-mode", "SU-swap", "SU-e2e-test"} == {
        r["id"] for r in sec["rows"]
    }
    assert "UPG-on-request" in out.data["text"] and "SU-facade-mode" in out.data["text"]


def test_what_can_start_and_what_waits_for_another_phase(feature):
    sec, out = _feature(feature)
    assert set(sec["can_start"]) == {"UPG-on-request", "SU-swap"}
    assert "free lanes are not checked" in out.data["text"], "nor promised"
    row = _row(sec, "SU-facade-mode")
    assert row["label"] == "open"
    assert row["waits_for"] == [{"id": "MTD-call", "state": "open", "phase": "P-tools"}]
    assert sec["blockers_elsewhere"] == [
        {"id": "MTD-call", "state": "open", "phase": "P-tools"},
        {"id": "PM-call", "state": "open", "phase": "P-tools"},
    ], "what the blocker itself waits for is named too, after it"
    assert "PM-call" in out.data["text"]


def test_a_claimed_task_is_not_offered(feature):
    import time

    EventLog(feature, "agent-test").append(
        "lease.acquired", "SU-swap", {"holder": "alice", "ttl_s": 3600, "at": time.time()}
    )
    sec, _out = _feature(feature)
    assert sec["can_start"] == ["UPG-on-request"]
    assert _row(sec, "SU-swap")["holder"] == "alice"


def test_only_what_the_scheduler_would_offer_can_start(feature):
    """Also not: work waiting for its review, merged but not completed, left by a lost agent,
    or writing a file another agent holds."""
    import time

    log = EventLog(feature, "agent-test")
    for iid in ("SU-review", "SU-merged", "SU-lost", "SU-clash", "SU-holder"):
        _task(log, iid, f"Part {iid}", parent="P-soft", globs=["src/one.py"] if iid in ("SU-clash", "SU-holder") else [])  # fmt: skip
    log.append("pr.opened", "SU-review", {"number": 1, "url": "https://example.invalid/1"})
    log.append("worktree.merged", "SU-merged", {"sha": "a" * 40, "into": "main"})
    log.append("item.started", "SU-lost", {})  # and nobody holds it
    log.append(
        "lease.acquired",
        "SU-holder",
        {"holder": "alice", "ttl_s": 3600, "at": time.time(), "globs": ["src/one.py"]},
    )
    sec, out = _feature(feature)
    assert set(sec["can_start"]) == {"UPG-on-request", "SU-swap"}, sec["rows"]
    for iid in ("SU-review", "SU-merged", "SU-lost", "SU-clash"):
        assert _row(sec, iid)["why"], iid
    assert "SU-lost can start" not in out.data["text"]


def test_an_end_to_end_test_is_found_past_the_cut_of_its_title(feature):
    _task(EventLog(feature, "agent-test"), "SU-last", "x" * 90 + " end-to-end", parent="P-soft")
    assert "SU-last" in _feature(feature)[0]["open_e2e"]


def test_only_the_decisions_the_tasks_cite_are_named(feature):
    sec, out = _feature(feature)
    assert [d["id"] for d in sec["decisions"]] == ["D-flow-r3"]
    assert "D-other" not in out.data["text"]


def test_the_open_end_to_end_tests_and_the_limit_of_a_commit_are_said(feature):
    _done(EventLog(feature, "agent-test"), "SU-a")
    sec, out = _feature(feature)
    assert sec["open_e2e"] == ["SU-e2e-test"]
    assert "does not prove" in out.data["text"]
    assert "implemented" not in out.data["text"].lower()


# -- one test per label -------------------------------------------------------------------------


def test_a_commit_on_the_base_whose_files_are_there_is_evidence(feature):
    sha = _commit(feature, "src/swap.py")
    _done(EventLog(feature, "agent-test"), "SU-a", sha)
    row = _row(_feature(feature)[0], "SU-a")
    assert (row["label"], row["commit"], row["paths"]) == (FOUND, sha, 1)


def test_a_merge_commit_names_what_it_brought(feature):
    main = _git(feature, "rev-parse", "--abbrev-ref", "HEAD")
    _git(feature, "checkout", "-q", "-b", "side")
    _commit(feature, "src/side.py")
    _git(feature, "checkout", "-q", main)
    _commit(feature, "src/main.py")
    _git(feature, "merge", "-q", "--no-ff", "-m", "merge SU-a", "side")
    _done(EventLog(feature, "agent-test"), "SU-a", _git(feature, "rev-parse", "HEAD"))
    row = _row(_feature(feature)[0], "SU-a")
    assert (row["label"], row["files"]) == (FOUND, ["src/side.py"]), "not what main had already"


def test_done_without_a_commit(feature):
    _done(EventLog(feature, "agent-test"), "SU-a")
    assert _row(_feature(feature)[0], "SU-a")["label"] == NO_COMMIT


def test_a_commit_that_is_not_on_the_base(feature):
    main = _git(feature, "rev-parse", "--abbrev-ref", "HEAD")
    _git(feature, "checkout", "-q", "-b", "side")
    sha = _commit(feature, "src/side.py")
    _git(feature, "checkout", "-q", main)
    _done(EventLog(feature, "agent-test"), "SU-a", sha)
    assert _row(_feature(feature)[0], "SU-a")["label"] == OFF_BASE


def test_a_commit_that_was_reverted_and_one_whose_revert_was_reverted(feature):
    log = EventLog(feature, "agent-test")
    gone, back = _commit(feature, "src/gone.py"), _commit(feature, "src/back.py")
    _git(feature, "revert", "--no-edit", gone)
    _git(feature, "revert", "--no-edit", back)
    _git(feature, "revert", "--no-edit", "HEAD")
    _done(log, "SU-gone", gone)
    _done(log, "SU-back", back)
    sec, _out = _feature(feature)
    assert _row(sec, "SU-gone")["label"] == REVERTED
    assert _row(sec, "SU-back")["label"] == FOUND


def test_an_odd_file_name_stays_on_its_line_and_exact_in_the_data(feature):
    odd = "src/old\n\x1bname.py"
    _done(EventLog(feature, "agent-test"), "SU-a", _commit(feature, odd))
    _git(feature, "rm", "-q", odd)
    _git(feature, "commit", "-q", "-m", "gone")
    sec, out = _feature(feature)
    assert _row(sec, "SU-a")["missing"] == [odd]
    assert "src/old\\n\\x1bname.py" in out.data["text"] and "\x1b" not in out.data["text"]


def test_a_landing_that_removes_a_file_is_evidence_until_the_file_is_back(feature):
    _commit(feature, "src/legacy.py")
    _git(feature, "rm", "-q", "src/legacy.py")
    _git(feature, "commit", "-q", "-m", "drop it")
    _done(EventLog(feature, "agent-test"), "SU-a", _git(feature, "rev-parse", "HEAD"))
    row = _row(_feature(feature)[0], "SU-a")
    assert (row["label"], row["files"]) == (FOUND, ["src/legacy.py"])
    _commit(feature, "src/legacy.py")
    assert _row(_feature(feature)[0], "SU-a")["label"] == REVERTED


def test_a_commit_that_changed_none_of_the_items_files_is_no_evidence(feature):
    log = EventLog(feature, "agent-test")
    _done(log, "SU-a", _commit(feature, "docs/other.md"))
    log.append("task.updated", "SU-a", {"landed_paths": ["src/feature.py"]})
    assert _row(_feature(feature)[0], "SU-a")["label"] == NO_FILES
    _git(feature, "revert", "--no-edit", "HEAD")
    assert _row(_feature(feature)[0], "SU-a")["label"] == REVERTED, "that one is still said"


def _landed_as_three(feature, iid: str = "SU-a") -> list[str]:
    """A landing without a merge commit: the item's file, a file it drops again, a document."""
    before = _git(feature, "rev-parse", "HEAD")
    shas = [_commit(feature, "src/feature.py", iid), _commit(feature, "src/draft.py")]
    _git(feature, "rm", "-q", "src/draft.py")
    _git(feature, "commit", "-q", "-m", "drop the draft")
    last = _commit(feature, "docs/feature.md", iid)
    log = EventLog(feature, "agent-test")
    _task(log, iid, "Part of it", parent="P-soft")
    log.append("worktree.merged", iid, {"sha": last, "landed_before": before, "landed_after": last})
    log.append("item.completed", iid, {"sha": last})
    return shas


def test_a_landing_of_several_commits_is_judged_whole(feature):
    first, _second = _landed_as_three(feature)
    EventLog(feature, "agent-test").append("task.updated", "SU-a", {"landed_paths": ["src/**"]})
    row = _row(_feature(feature)[0], "SU-a")
    assert (row["label"], row["files"]) == (FOUND, ["src/feature.py"]), row
    _git(feature, "revert", "--no-edit", first)
    assert _row(_feature(feature)[0], "SU-a")["label"] == REVERTED


def test_a_corrected_commit_is_the_one_that_is_judged(feature):
    """`correct --field sha` leaves the landed range as it was."""
    _landed_as_three(feature)
    right = _commit(feature, "src/right.py")
    EventLog(feature, "agent-test").append("item.completed", "SU-a", {"sha": right})
    row = _row(_feature(feature)[0], "SU-a")
    assert (row["label"], row["commit"], row["files"]) == (FOUND, right, ["src/right.py"])


def test_a_range_that_does_not_lead_to_its_start_is_not_checked(feature):
    _landed_as_three(feature)
    EventLog(feature, "agent-test").append("worktree.merged", "SU-a", {
        "sha": (sha := _git(feature, "rev-parse", "HEAD")), "landed_before": "b" * 40, "landed_after": sha})  # fmt: skip
    row = _row(_feature(feature)[0], "SU-a")
    assert row["label"] == NOT_CHECKED and "range" in row["why"]


def test_a_path_that_was_renamed_later(feature):
    sha = _commit(feature, "src/old.py")
    _git(feature, "mv", "src/old.py", "src/new.py")
    _git(feature, "commit", "-q", "-m", "rename")
    _done(EventLog(feature, "agent-test"), "SU-a", sha)
    row = _row(_feature(feature)[0], "SU-a")
    assert (row["label"], row["missing"]) == (MOVED, ["src/old.py"])


def test_a_commit_git_does_not_know_is_not_checked_and_spoils_no_other(feature):
    log = EventLog(feature, "agent-test")
    sha = _commit(feature, "src/swap.py")
    _done(log, "SU-a", sha)
    _done(log, "SU-lost", "0123456789" * 4)
    sec, _out = _feature(feature)
    assert _row(sec, "SU-lost")["label"] == NOT_CHECKED
    assert _row(sec, "SU-a")["label"] == FOUND


def test_without_git_nothing_is_checked_and_nothing_is_guessed(feature, monkeypatch):
    sha = _commit(feature, "src/swap.py")
    log = EventLog(feature, "agent-test")
    _done(log, "SU-a", sha)
    _done(log, "SU-b")
    monkeypatch.setattr(
        G, "run", lambda *a, **k: G.GitResult(G.UNAVAILABLE, "", "no git", unavailable=True)
    )
    sec, out = _feature(feature)
    assert _row(sec, "SU-a")["label"] == NOT_CHECKED
    assert _row(sec, "SU-b")["label"] == NO_COMMIT, "that one the log itself says"
    assert "no git" in out.data["text"], "why it was not checked is said"


# -- shape and cost -----------------------------------------------------------------------------


def test_no_match_says_so(feature):
    out = _pack(feature, "zebra quartz umbrella", sections="feature")
    sec = _section(out, "feature")
    assert sec["status"] == "empty" and not sec["rows"]


def test_a_finished_phase_is_still_found(feature):
    log = EventLog(feature, "agent-test")
    for iid in ("SU-swap", "UPG-on-request", "SU-facade-mode", "SU-e2e-test", "P-soft"):
        log.append("item.completed", iid, {})
    sec, _out = _feature(feature)
    assert sec["phase"] == "P-soft" and len(sec["rows"]) == 4 and sec["can_start"] == []


def test_the_phase_option_chooses_the_phase(feature):
    sec, _out = _feature(feature, phase="P-tools")
    assert sec["phase"] == "P-tools" and {r["id"] for r in sec["rows"]} == {"MTD-call", "PM-call"}


def test_the_caps_say_what_they_cut(feature):
    log = EventLog(feature, "agent-test")
    sha = _commit(feature, "src/swap.py")
    for i in range(5):
        _done(log, f"SU-n{i}", sha)
    (feature / ".ddflow").mkdir(exist_ok=True)
    (feature / ".ddflow" / "config.toml").write_text(
        "[intake]\nfeature_rows = 6\nlanding_items = 2\n"
    )
    sec, out = _feature(feature)
    assert len(sec["rows"]) == 6 and sec["left_out"] == 3
    assert sec["counts"][FOUND] == 2 and sec["counts"][NOT_CHECKED] == 3
    assert "[intake].landing_items = 2" in out.data["text"]


def test_a_tight_budget_keeps_more_of_the_feature_than_of_the_other_sections(feature):
    log = EventLog(feature, "agent-test")
    for i in range(12):
        _task(
            log,
            f"SU-m{i:02}",
            f"Soft upgrade and restart of the MCP server, step {i}",
            parent="P-soft",
        )
    whole = _pack(feature, QUESTION, rows=12, max_chars=60000)
    cut = _pack(feature, QUESTION, rows=12, max_chars=len(whole.data["text"]) * 2 // 3)
    shown = {s["name"]: len(s["rows"]) for s in cut.data["sections"]}
    assert shown["feature"] > shown["open"]


def _processes(feature, monkeypatch) -> int:
    """How many processes the section starts, beyond those of any other section."""
    from ddflow.api.plan_request import plan_request_pack

    started: list[list[str]] = []
    real = subprocess.Popen.__init__

    def counted(self, args, *a, **k):
        started.append([str(x) for x in args])
        return real(self, args, *a, **k)

    plan_request_pack(feature, QUESTION, sections="open")  # what a process asks only once
    with monkeypatch.context() as m:
        m.setattr(subprocess.Popen, "__init__", counted)
        plan_request_pack(feature, QUESTION, sections="open")
        without = len(started)
        plan_request_pack(feature, QUESTION, sections="feature")
    return len(started) - 2 * without


def test_no_event_and_as_many_git_processes_for_one_task_as_for_thirty(feature, monkeypatch):
    log = EventLog(feature, "agent-test")
    _done(log, "SU-n", _commit(feature, "src/n.py"))
    one = _processes(feature, monkeypatch)
    for i in range(30):
        _done(log, f"SU-n{i}", _commit(feature, f"src/n{i}.py"))
    before = len(T._events(feature))
    # which base (at most three questions), the commits, and per base: reachable, tree, reverts
    assert _processes(feature, monkeypatch) == one <= 7
    assert len(T._events(feature)) == before


def test_landings_of_several_commits_add_two_processes_however_many(feature, monkeypatch):
    _done(EventLog(feature, "agent-test"), "SU-n", _commit(feature, "src/n.py"))
    plain = _processes(feature, monkeypatch)
    for i in range(4):
        _landed_as_three(feature, f"SU-m{i}")
    assert _processes(feature, monkeypatch) == plain + 2


def test_the_command_prints_the_same_section(feature):
    sec, out = _feature(feature)
    code, said, err = T.run_cli(
        feature, "plan", "request", QUESTION, "--section", "feature", "--json"
    )
    assert code == 0, err
    data = json.loads(said)
    data = data.get("data", data)
    mine = next(s for s in data["sections"] if s["name"] == "feature")
    assert mine == json.loads(json.dumps(sec)) and data["text"] == out.data["text"]
