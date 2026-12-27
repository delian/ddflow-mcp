"""``kilo run --format json`` stream, read live on kilo 7.8.40 (2026-12-06, KILO-first-lane-readiness).

Two recordings. ``kilo-run-json-stream.jsonl`` is a SUCCESS run (a local kimi model, exit 0, a write
then a read tool call and a final text; scratch paths and ids redacted). ``kilo-run-json-error.jsonl``
is the ERROR path: the Kilo Gateway login had lapsed (HTTP 401), so that run exited 1 after one
``error`` event and no model was reached. The success shapes (step_start, tool_use, step_finish,
text) are read from the success recording; kilo 7.8.18 (SW-live-smoke) read the same shapes before.
"""

from __future__ import annotations

import json
from pathlib import Path

from ddflow.services.engines import stream_map
from ddflow.services.lanes import opencode as OC

FIXTURE = Path(__file__).parent / "fixtures" / "harness" / "kilo-run-json-error.jsonl"
STREAM = FIXTURE.with_name("kilo-run-json-stream.jsonl")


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


def test_recorded_success_stream_maps_session_tools_usage_and_final_text():
    lines = STREAM.read_text("utf-8").splitlines()
    rules = stream_map.parse_rules(list(OC.STREAM_RULES))
    evs = list(stream_map.map_stream(lines, rules))
    kinds = [e.event for e in evs]
    assert kinds == [
        "started",
        "tool",
        "usage",
        "started",
        "tool",
        "usage",
        "started",
        "settled",
        "usage",
    ]
    assert evs[0].fields["session"].startswith("ses_REDACTED")
    assert [e.fields["name"] for e in evs if e.event == "tool"] == ["write", "read"]
    assert all(e.fields["status"] == "completed" for e in evs if e.event == "tool")
    usage = [e.fields for e in evs if e.event == "usage"]
    assert [u["tokens"] for u in usage] == [27884, 27980, 28101]  # per step, not cumulative
    assert all(u["cost"] == 0 for u in usage)
    assert evs[7].fields["text"].startswith("Created")


def test_success_fixture_holds_no_scratch_path_or_key():
    text = STREAM.read_text("utf-8")
    assert "/tmp/SCRATCH" in text and "kilo-probe" not in text
    for leak in ("apiKey", "Bearer", "Authorization"):
        assert leak not in text


_LAN_KIMI = """
[route.lan-kimi]
class = "local"
endpoint = { v = { kind = "openai", base_url = "http://192.0.2.7:8000/v1", api_key_env = "", model = "moonshotai/Kimi-K3.1-Pro" }, s = "verified", src = "t", d = "2026-12-06" }
tool_call = { v = true, s = "verified", src = "kilo run probe, 2026-12-06", d = "2026-12-06" }
streaming = { v = true, s = "verified", src = "t", d = "2026-12-06" }
concurrency = { v = 2, s = "verified", src = "t", d = "2026-12-06" }
"""


def test_a_keyless_lan_route_reaches_the_lane_home_and_the_model_name_matches(tmp_path):
    """The lane's private HOME has no ~/.config/kilo/kilo.jsonc, so the route block must carry the
    provider: kilo is told ``--model ddflow-lan-kimi/<served id>`` and finds that provider and model
    in the block under ``<home>/.config/kilo`` (offline; no kilo run)."""
    from ddflow.services import modelreg
    from ddflow.services.lanes import endpoint as E

    (tmp_path / "models.toml").write_text(_LAN_KIMI)
    cat = modelreg.load(local_dir=tmp_path)
    home = tmp_path / "home"
    prep = E.prepare(cat, "lan-kimi", "kilo", home)
    assert isinstance(prep, E.Prepared), prep
    assert prep.model == "ddflow-lan-kimi/moonshotai/Kimi-K3.1-Pro"
    assert prep.config.is_relative_to(home / ".config" / "kilo")
    doc = json.loads(prep.config.read_text("utf-8"))
    prov_id, _, served = prep.model.partition("/")
    assert served in doc["provider"][prov_id]["models"]
    assert doc["model"] == prep.model


def test_success_fixture_keeps_distinct_ids_per_part_and_step():
    rows = [json.loads(x) for x in STREAM.read_text("utf-8").splitlines()]
    assert len({r["part"]["id"] for r in rows}) == len(rows)  # one id per part
    assert len({r["part"]["messageID"] for r in rows}) == 3  # one message per step
    assert len({r["sessionID"] for r in rows}) == 1


def test_an_opencode_2_error_line_keeps_its_message():
    """B-opencode-stream-error-shape: opencode 2.4.1 puts the message at ``error.message``,
    Kilo at ``error.data.message``. The line's shape is the one a 401 printed."""
    line = json.dumps(
        {
            "type": "error",
            "sessionID": "ses_REDACTED",
            "error": {"type": "provider.auth", "message": "invalid api key", "status": 401},
        }
    )
    (ev,) = stream_map.map_stream([line], stream_map.parse_rules(list(OC.STREAM_RULES)))
    assert (ev.event, ev.fields) == ("error", {"message": "invalid api key"})


def test_error_data_on_another_kind_of_line_does_not_reclassify_it():
    line = json.dumps(
        {"type": "text", "part": {"text": "working"}, "error": {"data": {"message": "old"}}}
    )
    (ev,) = stream_map.map_stream([line], stream_map.parse_rules(list(OC.STREAM_RULES)))
    assert (ev.event, ev.fields) == ("settled", {"text": "working"})
