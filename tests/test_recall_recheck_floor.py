"""B6cc80024eb: the mid-work re-recall has a relevance floor of its own.

`recall_recheck` scored the live lessons against the held item and kept those at or above
`[dedupe].show_floor` (0.35), the cosine at which an add lists a likely DUPLICATE. Related
text scores far lower than a duplicate: on a sample of 40 recent tasks against the 139 live
lessons the best match had a median of 0.16 and a maximum of 0.44, so 891 re-recalls in the
log surfaced no lesson at all. The floor is now `[cadence].recall_recheck_floor`, tuned on
that sample (docs/guide/configuration.md says how).
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.infra.store import similar_records
from ddflow.services import recall as RC
from ddflow.services import similar as sim

RELEVANT = "L-format-before-commit"
FILLER = (
    ("Renew the lease with heartbeat", "Run ddflow heartbeat during every long gate."),
    ("Regenerate golden pins last", "Generated snapshots go stale when another lane merges."),
    ("Triage every reviewer finding", "Each finding needs a refuted or confirmed verdict."),
    ("Never edit the primary checkout", "Work only in the claimed worktree."),
    ("Run only the relevant tests", "Select the test files your change reaches."),
    ("Update docs with the change", "A behaviour change ships its guide paragraph."),
    ("Sorting the grocery list", "Buy eggs and milk before the store closes."),
)
TITLE, BODY = "Green the merge job", "Python formatting complaints from the lint step"


def _lesson(repo: Path, lid: str, title: str, rule: str) -> None:
    code, out, err = run_cli(repo, "lesson", "add", "--id", lid, "--title", title, "--rule", rule)
    assert code == 0, out + err


def _queued(repo: Path, agent: str = "alpha") -> None:
    """A relevant lesson among unrelated ones, and a claimed task that only SHARES a few
    words with it: related, not a duplicate."""
    run_cli(repo, "init")
    _lesson(
        repo,
        RELEVANT,
        "Run ruff format before committing Python files",
        "Run ruff format and ruff check on the Python files you changed before every commit, "
        "or the CI lint job fails the merge.",
    )
    for i, (title, rule) in enumerate(FILLER):
        _lesson(repo, f"L-filler-{i}", title, rule)
    code, out, err = run_cli(
        repo, "task", "add", "T1", "--title", TITLE, "--body", BODY, "--globs", "i/*", "--new"
    )
    assert code == 0, out + err
    code, out, err = run_cli(repo, "claim", "T1", "--no-worktree", agent=agent)
    assert code == 0, out + err


def _score(repo: Path) -> float:
    st = fold(EventLog(repo).read_all(), strict=False)
    records = [r for r in similar_records(st) if r["kind"] == "lesson"]
    it = st.items["T1"]
    hits = sim.build(records).query(
        {"title": it.title, "body": f"{it.body} {' '.join(it.tags)}"}, limit=None, kinds=("lesson",)
    )
    return dict(hits)[RELEVANT]


def test_a_related_lesson_below_the_duplicate_floor_is_recalled_mid_work(repo):
    _queued(repo)
    cfg = Config.load()
    score = _score(repo)
    # the premise: related, not duplicate -- the old floor could never show it
    assert cfg.cadence.recall_recheck_floor <= score < cfg.dedupe.show_floor, score
    st = fold(EventLog(repo).read_all(), strict=False)
    assert RELEVANT in [rid for rid, _ in RC.matched_lessons(st, "T1", cfg)]


def test_an_unrelated_lesson_stays_below_the_floor(repo):
    _queued(repo)
    st = fold(EventLog(repo).read_all(), strict=False)
    ids = [rid for rid, _ in RC.matched_lessons(st, "T1", Config.load())]
    assert "L-filler-6" not in ids  # the grocery list


def test_the_floor_is_its_own_knob_not_the_duplicate_threshold(repo, monkeypatch):
    _queued(repo)
    st = fold(EventLog(repo).read_all(), strict=False)
    monkeypatch.setenv("DDFLOW_DEDUPE_SHOW_FLOOR", "0.99")  # no effect on the recheck
    assert RELEVANT in [rid for rid, _ in RC.matched_lessons(st, "T1", Config.load())]
    monkeypatch.setenv("DDFLOW_CADENCE_RECALL_RECHECK_FLOOR", "0.9")  # the knob that does
    assert RC.matched_lessons(st, "T1", Config.load()) == []


def test_a_due_heartbeat_surfaces_the_related_lesson(repo, monkeypatch):
    _queued(repo, agent="beta")
    monkeypatch.setenv("DDFLOW_CADENCE_RECALL_RECHECK_S", "2")
    monkeypatch.setenv("DDFLOW_CADENCE_RECALL_RECHECK_MAX", "0")
    time.sleep(2.3)
    code, out, err = run_cli(repo, "heartbeat", "T1", agent="beta")
    assert code == 0, out + err
    assert RELEVANT in out + err
