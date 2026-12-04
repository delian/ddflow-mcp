"""A confirmed finding is FILED only when its probe names live tracked work (B0c9c5bdc79).

`failed_review._filed` read any word of a triage probe as a filing when it equalled any item or
bug id. Removed items stay in the state, so the removed item `exits` turned "the loop exits early"
into a filing, and `complete` (and the `gate status` note) let the confirmed finding pass. Now a
removed or abandoned item and a bug closed invalid are no filing, and a plain lowercase word
counts only in the explicit `filed as <id>` form.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from test_complete_failed_review_gate import _complete, _setup
from test_confirmed_findings_block import BLOCKER, _confirmed, _passed_over_it

from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.gates.failed_review import _filed, _filing_ids

HELD = "complete holds 1 confirmed finding(s)"


def _cli(repo: Path, *args: str) -> str:
    code, out, err = run_cli(repo, *args)
    assert code == 0, out + err
    return out + err


def _task(repo: Path, tid: str) -> None:
    _cli(
        repo, "task", "add", tid, "--title", f"tracked work {tid}", "--globs", f"{tid}.py", "--new"
    )


def _status(repo: Path) -> str:
    return run_cli(repo, "gate", "status", "T1")[1]


def _blocks(repo: Path) -> None:
    """`complete` and the `gate status` note agree that the finding still holds."""
    assert BLOCKER in _complete(repo)[1]
    assert HELD in _status(repo)


def test_a_word_that_names_a_removed_item_is_no_filing(repo, tmp_path):
    _setup(repo, tmp_path)
    _task(repo, "exits")
    _cli(repo, "remove", "exits", "--reason", "filed by mistake")
    _confirmed(repo, probe="fixed in a6af3ca: the loop exits early now")
    _passed_over_it(repo)
    _blocks(repo)


def test_filed_as_a_removed_item_is_no_filing(repo, tmp_path):
    _setup(repo, tmp_path)
    _task(repo, "T9")
    _cli(repo, "remove", "T9", "--reason", "filed by mistake")
    _confirmed(repo, probe="filed as T9")
    _passed_over_it(repo)
    _blocks(repo)


def test_filed_as_an_abandoned_task_is_no_filing(repo, tmp_path):
    _setup(repo, tmp_path)
    _task(repo, "T8")
    _cli(repo, "abandon", "T8", "--reason", "nobody will do it")
    _confirmed(repo, probe="filed as T8")
    _passed_over_it(repo)
    _blocks(repo)


def test_filed_as_a_bug_closed_invalid_is_no_filing(repo, tmp_path):
    _setup(repo, tmp_path)
    bug = _bug(repo, "x.py is wrong")
    _cli(repo, "bug", "invalid", bug, "--reason", "not a defect after all")
    _confirmed(repo, probe=f"filed as {bug}")
    _passed_over_it(repo)
    _blocks(repo)


def test_a_plain_word_live_id_counts_only_in_the_filed_as_form(repo, tmp_path):
    _setup(repo, tmp_path)
    _task(repo, "later")
    _confirmed(repo, probe="fixed later, in the next round")
    _passed_over_it(repo)
    _blocks(repo)


def test_filed_as_a_live_plain_word_task_is_a_filing(repo, tmp_path):
    _setup(repo, tmp_path)
    _task(repo, "later")
    _confirmed(repo, probe="filed as later")
    _passed_over_it(repo)
    assert BLOCKER not in _complete(repo)[1]
    assert HELD not in _status(repo)


def test_filed_as_an_open_task_is_a_filing(repo, tmp_path):
    _setup(repo, tmp_path)
    _task(repo, "T7")
    _confirmed(repo, probe="filed as T7.")
    _passed_over_it(repo)
    assert BLOCKER not in _complete(repo)[1]
    assert HELD not in _status(repo)


def test_failed_review_status_tracks_live_filing(repo, tmp_path):
    _setup(repo, tmp_path)
    _confirmed(repo, probe="filed as T7")
    before = json.loads(_cli(repo, "--json", "gate", "status", "T1"))
    assert "critic" in before["blocked_by"]

    _task(repo, "T7")
    filed = json.loads(_cli(repo, "--json", "gate", "status", "T1"))
    assert dict(filed["rows"])["critic"] == "failed"
    assert "critic" in filed["done"]
    assert "critic" not in filed["blocked_by"]

    _cli(repo, "remove", "T7", "--reason", "filed by mistake")
    removed = json.loads(_cli(repo, "--json", "gate", "status", "T1"))
    assert "critic" in removed["blocked_by"]
    assert "critic" not in removed["done"]


def _bug(repo: Path, summary: str) -> str:
    before = set(fold(EventLog(repo).read_all(), strict=False).bugs)
    _cli(repo, "bug", "found", "--new", "--summary", summary, "--item", "T1", "--no-task")
    return next(iter(set(fold(EventLog(repo).read_all(), strict=False).bugs) - before))


def test_filed_as_an_open_bug_is_a_filing(repo, tmp_path):
    _setup(repo, tmp_path)
    bug = _bug(repo, "x.py is wrong")
    _confirmed(repo, probe=f"filed as {bug}")
    _passed_over_it(repo)
    assert BLOCKER not in _complete(repo)[1]
    assert HELD not in _status(repo)


def test_filing_ids_are_the_live_records(repo, tmp_path):
    _setup(repo, tmp_path)
    for tid in ("T7", "T8", "T9"):
        _task(repo, tid)
    _cli(repo, "abandon", "T8", "--reason", "nobody will do it")
    _cli(repo, "remove", "T9", "--reason", "filed by mistake")
    open_bug = _bug(repo, "x.py is wrong")
    dead_bug = _bug(repo, "y.py looked wrong")
    _cli(repo, "bug", "invalid", dead_bug, "--reason", "not a defect after all")
    ids = _filing_ids(fold(EventLog(repo).read_all(), strict=False))
    assert {"T1", "T7", open_bug} <= ids and not {"T8", "T9", dead_bug} & ids


def test_a_plain_word_needs_the_filed_as_form():
    known = {"exits", "later", "T1", "fix-x.y"}
    assert not _filed("the loop exits early", known)
    assert not _filed("fixed later", known)
    assert _filed("filed as later", known) and _filed("Filed as exits.", known)
    assert _filed("T1: fixed later", known) and _filed("tracked in (fix-x.y)", known)
