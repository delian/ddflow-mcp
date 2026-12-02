"""Native owner ordering and bounded raw-content snapshots."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from approvals_harness_support import (
    _a_person,  # noqa: F401 -- autouse isolation fixture
    _file,
    _native_answer_rows,
    _test_cfg,
    _transcript,
)

from ddflow.services.approvals import harness as H


@pytest.fixture
def cfg(tmp_path):
    return _test_cfg(tmp_path)


def test_multiple_native_owners_keep_their_transcript_order(log, cfg, monkeypatch):
    row = _file(log, cfg)
    root = Path(cfg.approvals.transcript_dirs[0]) / "shared-native"
    cfg.approvals.transcript_dirs = [str(root)]

    def owner(name, tool):
        return SimpleNamespace(
            id=name,
            transcripts=SimpleNamespace(
                none=False, root=(str(root),), session_db="", question_tool=tool
            ),
        )

    monkeypatch.setattr(
        H.harnessreg,
        "load_in",
        lambda project_root=None, directory=None: [owner("alpha", "ask_a"), owner("beta", "ask_b")],
    )
    question = H.payload(row, cfg)["questions"][0]["question"]
    yes, no = H.labels(row["id"])
    _transcript(
        cfg,
        "rollout-multi-owner",
        [
            *_native_answer_rows(question, no, yes, "ask_b", "call_older"),
            *_native_answer_rows(question, yes, no, "ask_a", "call_newer"),
        ],
    )

    hit = H.find(cfg, row)
    assert [(c.answer, c.tool_use_id) for c in H.find_all(cfg, row)] == [
        (no, "ask_b:call_older:0"),
        (yes, "ask_a:call_newer:0"),
    ]
    hit = H.find(cfg, row)
    assert hit is not None and hit.answer == yes
    assert hit.tool_use_id == "ask_a:call_newer:0"


def test_raw_snapshots_live_only_for_current_file(log, cfg):
    row = _file(log, cfg)
    paths = [_transcript(cfg, f"snapshot-{i}", []) for i in range(65)]
    memory = H._cache
    with memory._listing_cache():
        for path in paths:
            assert memory._PAGE_CONTENT.get() is None
            assert isinstance(H._transcript._scan_page(cfg, path, row, row["text"]), list)
            assert memory._PAGE_CONTENT.get() is None
        assert memory._SCANS.get()
    assert memory._PAGE_CONTENT.get() is None
