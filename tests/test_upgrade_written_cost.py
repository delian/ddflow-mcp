"""An apply asks git for the files' ids after a step that ran something, not after every step (B5ec4e53701).

A run records what it has written so far with each step, for the case that it is interrupted. Most of
some 1200 steps only acknowledge a feature; hashing every file after each of them started about 4900 git
processes and took half a minute on a tiny project.
"""

from __future__ import annotations

from pathlib import Path

from _upgrade_apply_support import go

from ddflow.infra.log import EventLog
from ddflow.services import upgrade_written as UW
from ddflow.services.upgrade_apply import _apply


def _steps(repo: Path) -> list[dict]:
    return [e.data for e in EventLog(repo, "x").read_all() if e.data.get("status") == "step"]


def test_a_step_that_only_acknowledges_hashes_nothing(old: Path, monkeypatch) -> None:
    looks: list[int] = []
    real = UW.written
    monkeypatch.setattr(UW, "written", lambda *a: looks.append(1) or real(*a))
    out = go(old, None, config_changes="agent")
    steps = _steps(old)
    ran = [s for s in steps if s["step_status"] != "acknowledged"]
    assert out["applied"] > 1 and len(steps) > 100, out["text"]
    assert len(ran) < len(steps), "some steps only acknowledge"
    assert len(looks) == len(ran) + 1, (
        "one look after each step that ran, one for the closing record"
    )


def test_every_step_still_records_what_was_written_so_far(old: Path, monkeypatch) -> None:
    """What each step recorded is what a fresh look gave at that moment."""
    fresh: list[dict] = []
    real_written, real_stepper = UW.written, _apply._stepper

    def stepper(repo, log, run, watch, before):
        on_step = real_stepper(repo, log, run, watch, before)

        def both(rec):
            fresh.append(real_written(repo, before))
            on_step(rec)

        return both

    monkeypatch.setattr(_apply, "_stepper", stepper)
    out = go(old, None, config_changes="agent")
    recorded = [s.get("written") or {} for s in _steps(old)]
    assert recorded == fresh and len(recorded) > 100, out["text"]
    assert any(fresh)
