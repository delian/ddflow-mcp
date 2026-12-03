"""Unresolvable transcript roots never acquire native-proof ownership."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from approvals_harness_support import (
    _a_person,  # noqa: F401 -- autouse isolation fixture
    _kilo_db,
    _test_cfg,
)

from ddflow.services.approvals import harness as H


@pytest.fixture
def cfg(tmp_path):
    return _test_cfg(tmp_path)


def test_an_unresolvable_jsonl_root_is_never_an_owner(monkeypatch, cfg, tmp_path):
    cfg.approvals.transcript_dirs = []
    bad = H.harnessreg.Transcripts(root=("\x00",), question_tool="question")
    monkeypatch.setattr(H.harnessreg, "load_in", lambda root: (SimpleNamespace(transcripts=bad),))
    assert H._dirs(cfg) == []
    sentinel_file = Path("/__ddflow_unresolved_transcript_root__/session.jsonl")
    assert H._native_tools(cfg, sentinel_file) == set()

    good = H.harnessreg.Transcripts(root=(str(tmp_path),), question_tool="question")
    monkeypatch.setattr(H.harnessreg, "load_in", lambda root: (SimpleNamespace(transcripts=good),))
    assert H._native_tools(cfg, tmp_path / "session.jsonl") == {"question"}


def test_an_unresolvable_session_root_is_not_a_candidate(monkeypatch, cfg, tmp_path):
    valid = _kilo_db(cfg, [], tmp_path / "valid.db")
    bad = H.harnessreg.TranscriptStore("bad", "\x00", "question")
    good = H.harnessreg.TranscriptStore("good", str(valid), "question")
    cfg.approvals.transcript_dirs = []
    monkeypatch.setattr(
        H.harnessreg, "session_stores", lambda root=None, directory=None: (bad, good)
    )

    candidates = H._session._store_candidates(cfg, (bad, good))
    assert [(store.harness, store.path) for store in candidates] == [("good", valid.resolve())]
    assert H._session_stores(cfg) == [H._SessionStore("good", valid.resolve(), "question")]
