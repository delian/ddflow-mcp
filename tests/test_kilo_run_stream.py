"""``kilo run --format json`` stream, read live on kilo 7.8.40 (2026-12-06, KILO-first-lane-readiness).

The recording is the ERROR path only: the Kilo Gateway login had lapsed (HTTP 401), so the run
exited 1 after one ``error`` event and no model was reached. A success stream (step_start,
tool_use, step_finish) was NOT recorded this run; its shapes stay those of kilo 7.8.18
(SW-live-smoke) and the synthetic ``harness/kilo/engines/stream.json``.
"""

from __future__ import annotations

import json
from pathlib import Path

from ddflow.services.engines import stream_map
from ddflow.services.lanes import opencode as OC

FIXTURE = Path(__file__).parent / "fixtures" / "harness" / "kilo-run-json-stream.jsonl"


def test_recorded_auth_error_maps_to_one_error_event():
    lines = FIXTURE.read_text("utf-8").splitlines()
    assert len(lines) == 1
    raw = json.loads(lines[0])
    assert raw["type"] == "error" and raw["sessionID"]  # the session id is also top level
    rules = stream_map.parse_rules(list(OC.STREAM_RULES))
    evs = list(stream_map.map_stream(lines, rules))
    assert [e.event for e in evs] == ["error"]
    assert "sign in again" in evs[0].fields["message"]


def test_recorded_fixture_holds_no_credential_or_response_body():
    text = FIXTURE.read_text("utf-8")
    assert "ses_REDACTED" in text
    for leak in ("responseBody", "x-vercel-id", "Bearer ey"):
        assert leak not in text
