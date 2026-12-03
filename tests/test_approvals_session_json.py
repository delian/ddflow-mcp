"""SQLite answer rows use decoded JSON identity and isolate malformed siblings."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest
from approvals_harness_support import (
    _a_person,  # noqa: F401 -- autouse isolation fixture
    _file,
    _kilo_db,
    _kilo_question,
    _kilo_tool,
    _test_cfg,
)

from ddflow.services.approvals import harness as H


@pytest.fixture
def cfg(tmp_path):
    return _test_cfg(tmp_path)


@pytest.mark.parametrize("malformed", [False, True], ids=["escaped-marker", "malformed-sibling"])
def test_session_rows_use_json_semantics_and_isolate_malformed_siblings(log, cfg, malformed):
    row = _file(log, cfg)
    yes, _ = H.labels(row["id"])
    part = _kilo_question(row["text"], yes)
    raw = json.dumps(part["data"])
    if not malformed:
        escaped = "".join(f"\\u{ord(character):04x}" for character in row["id"])
        raw = raw.replace(row["id"], escaped)
        assert row["id"] not in raw

    path = cfg._test_root / "session-rows.db"
    _kilo_db(cfg, [], path)
    with closing(sqlite3.connect(path)) as database:
        if malformed:
            database.execute(
                "INSERT INTO part(id, session_id, time_created, data) VALUES(?, ?, ?, ?)",
                ("bad-sibling", "ses_test", 999, "{"),
            )
        database.execute(
            "INSERT INTO part(id, session_id, time_created, data) VALUES(?, ?, ?, ?)",
            ("good", "ses_test", 1000, raw),
        )
        database.commit()

    store = H._SessionStore("fixture", path, _kilo_tool())
    hits = H.scan_session_store(store, row["text"], row["id"], 0.0)
    assert [hit.tool_use_id for hit in hits] == ["fixture:good"]
    assert [hit.answer for hit in hits] == [yes]
