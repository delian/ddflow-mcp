"""`ddflow metrics contention`: refusals grouped by contended glob, and the split/hot-file
research trigger with exponential backoff between a lower and an upper window.

The view reads ``lease.waiting`` events (a claim or a widening forced to wait because another
lease held files it asked for), groups the refusals by (contended glob, refusing kind), and
says which signatures are DUE for a ``DX-split-hot-file`` research task: refusals at the
threshold, fired only once the window has passed, with the window doubled on a negative
result and reset on a landed fix.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.config import Config
from ddflow.core.events import Event
from ddflow.services.metrics import contention as C

T0 = 1_800_000_000.0
H = 3600.0
MODEL = "ddflow/core/model.py"
KINDS = "ddflow/core/event_kinds.json"


def _at(at):
    from datetime import UTC, datetime

    return datetime.fromtimestamp(at, UTC).isoformat().replace("+00:00", "Z")


def _waiting_at(glob, kind, at, item="W1", lease_event="", agent="a"):
    return Event(
        kind="lease.waiting",
        subject=item,
        data={
            "holder": agent,
            "globs": [glob],
            "lease_event": lease_event,
            "on": [{"holder": "other", "item": "H1", "pair": [glob, glob]}],
            "at": at,
        },
        agent=agent,
        ts=_at(at),
    )


def _note_at(task, at):
    return Event(
        kind="research.recorded",
        subject=f"R-{task}",
        data={"item": task, "verdict": "REFUTED", "question": "split", "probe": "n/a"},
        agent="researcher",
        ts=_at(at),
    )


def _merge_at(task, at):
    return Event(
        kind="worktree.merged",
        subject=task,
        data={"landed_after": "x"},
        agent="m",
        ts=_at(at),
    )


def _run(events, now=T0, since=None, cfg=None):
    cfg = cfg or Config()
    return C.build(events, cfg, now, since)


def test_refusals_group_by_contended_glob_and_kind():
    cfg = Config()
    log = [
        _waiting_at(MODEL, "claim", T0),
        _waiting_at(MODEL, "commit", T0 + 1, lease_event="e1"),
        _waiting_at(MODEL, "commit", T0 + 2, lease_event="e2"),
        _waiting_at(KINDS, "claim", T0 + 3),
    ]
    m = _run(log, cfg=cfg)
    by = {(r["glob"], r["kind"]): r for r in m["by_glob"]}
    assert m["refusals"] == 4
    assert by[(MODEL, "claim")]["refusals"] == 1
    assert by[(MODEL, "commit")]["refusals"] == 2
    assert by[(KINDS, "claim")]["refusals"] == 1
    assert m["signatures"] == 3
    assert any("commit" in line for line in C.text(m).splitlines())


def test_an_empty_ask_is_a_withdrawal_not_a_refusal():
    empty = Event(
        kind="lease.waiting",
        subject="W1",
        data={"holder": "a", "globs": [], "lease_event": "e1", "on": [], "at": T0},
        agent="a",
        ts=_at(T0),
    )
    assert _run([empty])["refusals"] == 0


def test_dx_task_id_does_not_collide_between_distinct_globs():
    # `src/a.py` and `src-a.py` slug alike, and case is folded away: raw-glob fingerprints.
    a = C.dx_task_id("ddflow/core/model.py", "claim")
    b = C.dx_task_id("ddflow/core-model.py", "claim")
    c = C.dx_task_id("DDFLOW/CORE/MODEL.py", "claim")
    assert len({a, b, c}) == 3
    assert C.dx_task_id("ddflow/core/model.py", "claim") == a  # deterministic


def test_threshold_files_research_once_past_the_threshold():
    cfg = Config()
    cfg.metrics.contention_threshold = 3
    # Two refusals: under the threshold, nothing is due.
    m = _run([_waiting_at(MODEL, "claim", T0, item=f"W{i}") for i in range(2)], cfg=cfg)
    assert m["due"] == []
    # The third trips it: the signature is due and names its research task.
    m = _run([_waiting_at(MODEL, "claim", T0, item=f"W{i}") for i in range(3)], cfg=cfg)
    assert [d["glob"] for d in m["due"]] == [MODEL]
    assert m["due"][0]["task"] == C.dx_task_id(MODEL, "claim")
    assert m["due"][0]["research_count"] == 0


def test_backoff_min_and_max_windows_enforce_the_wobbled_window():
    cfg = Config()
    cfg.metrics.contention_threshold = 1
    cfg.metrics.contention_backoff_min_s = int(2 * H)
    cfg.metrics.contention_backoff_max_s = 7 * 86400
    task = C.dx_task_id(MODEL, "claim")

    # First round: one refusal at T0 files research immediately.
    log = [_waiting_at(MODEL, "claim", T0)]
    assert C.backoff(log, cfg, MODEL, "claim", T0)["fired"] is True

    # A negative result doubles the window: suppressed until T0 + 2*min.
    log += [_note_at(task, T0)]
    b = C.backoff(log, cfg, MODEL, "claim", T0 + 3 * H)
    assert not b["fired"]
    assert b["window_s"] == 4 * H
    assert b["next_at"] == T0 + 4 * H
    # Past the wobbled window, it fires again.
    assert C.backoff(log, cfg, MODEL, "claim", T0 + 5 * H)["fired"] is True

    # A second negative result doubles again (min * 4), still under the max.
    log += [_note_at(task, T0 + 6 * H)]
    b = C.backoff(log, cfg, MODEL, "claim", T0 + 6 * H)
    assert b["window_s"] == 8 * H

    # The upper bound caps the walk: enough negatives never exceed backoff_max_s.
    for i in range(20):
        log += [_note_at(task, T0 + 20 * H + i)]
    b = C.backoff(log, cfg, MODEL, "claim", T0 + 21 * H)
    assert b["window_s"] == cfg.metrics.contention_backoff_max_s


def test_a_landed_fix_resets_the_window_to_min():
    cfg = Config()
    cfg.metrics.contention_threshold = 1
    min_s = int(2 * H)
    cfg.metrics.contention_backoff_min_s = min_s
    cfg.metrics.contention_backoff_max_s = 7 * 86400
    task = C.dx_task_id(MODEL, "claim")
    log = [_waiting_at(MODEL, "claim", T0), _note_at(task, T0)]
    b = C.backoff(log, cfg, MODEL, "claim", T0 + 2)
    assert b["research_count"] == 1
    assert b["window_s"] == 2 * min_s  # one negative result doubles the window
    # A landed fix after the negative resets the walk to the lower bound.
    log += [_merge_at(task, T0 + 10 * H)]
    b = C.backoff(log, cfg, MODEL, "claim", T0 + 11 * H)
    assert b["window_s"] == min_s
    assert b["research_count"] == 0


def test_the_view_tells_an_empty_log_it_has_no_refusal():
    assert not _run([])["refusals"]


def test_the_cli_view_is_listed_and_answers(repo):
    run_cli(repo, "init")
    code, out, _ = run_cli(repo, "--json", "metrics", "contention", "--since", "7d")
    assert code == 2, out  # an empty log has no refusal
    assert json.loads(out)["view"] == "contention"
