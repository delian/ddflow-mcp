"""CP-backend-opencode: the `http-session` lane backend, a lane steered, read, stopped and asked its
status over a session HTTP API (`serve`, SSE `/event`, basic auth) by any agent whose server speaks
it. Every case runs against `FakeHttpClient` and `FakeEnv`: no server, no agent client, no model.

The cases fail on unfixed code: neither `services.lanes.http_session`, `api.lane_backend_http` nor
the `lanes.http_*` knobs existed. The routes and bodies are written from the server's own API
document (R-spawn-opencode-probe); a recorded exchange is not available on this host, so the
fixture says `recorded: false`.
"""

from __future__ import annotations

import base64
import json
import tomllib
from pathlib import Path

import pytest

from ddflow.adapters.fakes.env import FakeEnv
from ddflow.adapters.fakes.http import FakeHttpClient
from ddflow.api import lane_backend_http as LBH
from ddflow.api import lane_foreign_ids as LFI
from ddflow.config import Config
from ddflow.core import outcome as O
from ddflow.services.lanes import backend as B
from ddflow.services.lanes import http_session as HS

SSE = (Path(__file__).parent / "fixtures" / "xagent" / "opencode-sse" / "ok.sse").read_text()
URL = "http://127.0.0.1:4096"
SECRET = "s3cr3t-pw"


def _cfg(repo, **knobs):
    """Merge ``knobs`` into the local layer's `[lanes]` table (operator-only knobs live there)."""
    path = Path(repo) / ".ddflow" / "local" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    have = tomllib.loads(path.read_text()).get("lanes", {}) if path.exists() else {}
    lines = "\n".join(f"{k} = {json.dumps(v)}" for k, v in (have | knobs).items())
    path.write_text(f"[lanes]\n{lines}\n")


def _lane(repo, lane="L1", session="ses_oc1", backend="agentx"):
    from conftest import run_cli

    run_cli(repo, "init")
    assert LFI.lane_foreign_id(repo, lane, backend, "session-id", session, agent=lane).exit == 0
    _cfg(repo, http_url=URL)


def _be(env=None):
    client = FakeHttpClient()
    return LBH.HttpSessionBackend(client=client, env=FakeEnv(env or {})), client


# -- the pure layer --------------------------------------------------------------------------
def test_the_backend_is_a_registry_entry_with_the_verbs_it_has():
    be = B.backend_for("http-session")
    assert not isinstance(be, O.Outcome)
    assert be.verbs == {"steer", "report", "stop", "status", "logs"}  # not start: spawn starts
    assert B.call("http-session", "start", "/r", template="t", item="X").data["unavailable"]


def test_routes_default_and_are_overridable_by_name():
    routes, problems = HS.routes_from(["abort=POST /v2/{id}/stop"])
    assert not problems
    assert routes["abort"] == ("POST", "/v2/{id}/stop")
    assert routes["prompt"] == ("POST", "/session/{id}/prompt_async")
    _, bad = HS.routes_from(["nope=POST /x", "abort=FETCH /x", "prompt=POST x", "garbage"])
    assert len(bad) == 4


def test_a_session_id_is_filled_in_only_when_it_is_a_plain_token():
    assert HS.fill("/session/{id}/abort", "ses_oc1") == "/session/ses_oc1/abort"
    with pytest.raises(ValueError):
        HS.fill("/session/{id}/abort", "../x")


def test_dot_segment_ids_and_u2028_in_sse_are_handled():
    for bad in (".", "..", "..."):
        with pytest.raises(ValueError):
            HS.fill("/s/{id}", bad)
    ev, _ = HS.parse_sse('data: {"type":"x","t":"a\u2028b"}\n\n')
    assert ev and ev[0]["t"] == "a\u2028b"


def test_a_private_lan_address_is_not_loopback():
    from ddflow.adapters import http as H

    assert H.loopback_endpoint("http://127.0.0.1:1") and H.loopback_endpoint("http://localhost:1")
    assert H.loopback_endpoint("http://[::1]:1")
    assert not H.loopback_endpoint("http://box.home.arpa:1") and not H.loopback_endpoint(
        "http://x.example"
    )


def test_basic_auth_header():
    got = HS.basic_auth("u", "p")
    assert got == "Basic " + base64.b64encode(b"u:p").decode()


def test_sse_counts_dropped_frames():
    events, dropped = HS.parse_sse(
        SSE
        + "\ndata: {not json\n\n: keepalive\n\nevent: ping\n\ndata:\n\nx-keepalive: 1\n\nx-keepalive\n\ndata: [1]\n\n<html>login</html>"
        + '\n\nBad Gateway\n\n{"error":"unauthorized"}\n\n\ufeff<!DOCTYPE html>\n\n'
    )
    assert dropped == 8
    assert [e["type"] for e in events][:3] == [
        "server.connected",
        "session.created",
        "message.part.updated",
    ]
    assert all(isinstance(e, dict) for e in events)


def test_the_event_summary_for_one_session():
    events, _ = HS.parse_sse(SSE)
    s = HS.summarize(events, "ses_oc1")
    assert s["state"] == "idle" and s["text"] == "Edited src/a.py; tests pass."
    assert s["cost"] == pytest.approx(0.0043) and s["tokens"] == 2090
    assert HS.summarize(events, "other")["events"] == 0


def test_a_window_cut_mid_turn_reads_busy_not_unknown():
    ev = [
        {"type": "message.part.updated", "properties": {"part": {"sessionID": "s", "text": "work"}}}
    ]
    assert HS.summarize(ev, "s")["state"] == "busy"


def test_a_session_error_event_is_reported():
    ev = [
        {
            "type": "session.error",
            "properties": {"sessionID": "s", "error": {"data": {"message": "boom"}}},
        }
    ]
    s = HS.summarize(ev, "s")
    assert s["state"] == "error" and s["error"] == "boom"


# -- steer ----------------------------------------------------------------------------------
def test_steer_posts_the_text_as_a_prompt_to_the_recorded_session(repo):
    _lane(repo)
    _cfg(repo, http_url=URL)
    be, client = _be()
    client.when("POST", f"{URL}/session/ses_oc1/prompt_async", status=204)
    got = be.steer(repo, "L1", "please stop editing b.py", agent="L1")
    assert got.exit == O.OK, got
    call = client.calls[0]
    assert json.loads(call.body) == {
        "parts": [{"type": "text", "text": "please stop editing b.py"}]
    }
    assert call.headers["Content-Type"] == "application/json"
    assert "Authorization" not in call.headers  # no password in the environment


def test_the_password_goes_in_a_basic_auth_header_and_never_in_an_outcome(repo):
    _lane(repo)
    _cfg(repo, http_url=URL, http_user="op", http_password_env="LANE_PW")
    be, client = _be({"LANE_PW": SECRET})
    client.when("POST", f"{URL}/session/ses_oc1/prompt_async", status=204)
    got = be.steer(repo, "L1", "hi", agent="L1")
    assert client.calls[0].headers["Authorization"] == HS.basic_auth("op", SECRET)
    assert SECRET not in repr(got) and SECRET not in repr(got.data)
    client2 = FakeHttpClient().when("POST", None, prefix=True, status=401)
    be2 = LBH.HttpSessionBackend(client=client2, env=FakeEnv({"LANE_PW": SECRET}))
    bad = be2.steer(repo, "L1", "hi", agent="L1")
    assert bad.exit == O.REFUSED and "auth" in bad.reason.lower() and SECRET not in repr(bad)


def test_steer_empty_text_is_refused_before_any_request(repo):
    _lane(repo)
    be, client = _be()
    assert be.steer(repo, "L1", "  ", agent="L1").exit == O.REFUSED
    assert client.calls == []


def test_a_lane_with_no_session_id_is_unavailable_not_guessed(repo):
    from conftest import run_cli

    run_cli(repo, "init")
    be, client = _be()
    got = be.steer(repo, "nolane", "hi", agent="x")
    assert got.exit == O.NOTHING and got.data["unavailable"] and "session id" in got.reason
    assert client.calls == []


def test_no_server_address_is_unavailable_not_guessed(repo):
    from conftest import run_cli

    run_cli(repo, "init")
    LFI.lane_foreign_id(repo, "L1", "agentx", "session-id", "ses_1", agent="L1")
    be, client = _be()
    got = be.steer(repo, "L1", "hi", agent="L1")
    assert got.exit == O.NOTHING and "lanes.http_url" in got.reason and client.calls == []


def test_a_server_that_is_not_listening_is_unavailable_and_says_so(repo):
    _lane(repo)
    client = FakeHttpClient().when(None, None, prefix=True, raises="connection")
    be = LBH.HttpSessionBackend(client=client, env=FakeEnv())
    got = be.steer(repo, "L1", "hi", agent="L1")
    assert got.exit == O.NOTHING and got.data["unavailable"] and "127.0.0.1:4096" in got.reason


def test_a_remote_server_is_refused_unless_the_knob_allows_it(repo):
    _lane(repo)
    _cfg(repo, http_url="https://agents.example.com")  # and a LAN address is no better
    be, client = _be()
    got = be.steer(repo, "L1", "hi", agent="L1")
    assert got.exit == O.REFUSED and "http_allow_remote" in got.reason and client.calls == []


def test_the_session_id_found_is_any_harness_session_id_on_the_lane(repo):
    _lane(repo, backend="other-agent", session="ses_zz9")
    _cfg(repo, http_url=URL)
    be, client = _be()
    client.when("POST", f"{URL}/session/ses_zz9/prompt_async", status=204)
    assert be.steer(repo, "L1", "go", agent="L1").exit == O.OK


# -- stop and unblock -----------------------------------------------------------------------
def _children(client, parent, kids):
    client.when(
        "GET", f"{URL}/session/{parent}/children", body=json.dumps([{"id": k} for k in kids])
    )


def test_stop_aborts_the_children_deepest_first_then_the_session(repo):
    _lane(repo)
    be, client = _be()
    _children(client, "ses_oc1", ["c1", "c2"])
    _children(client, "c1", ["g1"])
    _children(client, "c2", [])
    _children(client, "g1", [])
    client.when("POST", f"{URL}/session/", prefix=True, body="true")
    got = be.stop(repo, "L1", agent="L1")
    assert got.exit == O.OK, got
    posts = [c.url.rsplit("/", 2)[-2] for c in client.calls if c.method == "POST"]
    assert posts == ["g1", "c2", "c1", "ses_oc1"]
    assert got.data["aborted"] == posts


def test_unblock_aborts_only_the_children_and_leaves_the_parent_running(repo):
    _lane(repo)
    be, client = _be()
    _children(client, "ses_oc1", ["c1"])
    _children(client, "c1", [])
    client.when("POST", f"{URL}/session/", prefix=True, body="true")
    got = be.unblock(repo, "L1", agent="L1")
    assert got.exit == O.OK
    assert [c.url for c in client.calls if c.method == "POST"] == [f"{URL}/session/c1/abort"]


def test_the_child_walk_is_bounded_by_the_knob(repo):
    _lane(repo)
    _cfg(repo, http_url=URL, http_max_children=2)
    be, client = _be()
    _children(client, "ses_oc1", ["c1", "c2", "c3", "c4"])
    client.when("GET", f"{URL}/session/", prefix=True, body="[]")
    client.when("POST", f"{URL}/session/", prefix=True, body="true")
    got = be.stop(repo, "L1", agent="L1")
    assert len(got.data["aborted"]) == 3  # two children and the session
    assert got.data["children_cut"] is True
    assert got.exit == O.FAIL and "http_max_children" in got.reason  # not a success


def test_a_failing_child_abort_is_named_and_the_session_is_still_aborted(repo):
    _lane(repo)
    be, client = _be()
    _children(client, "ses_oc1", ["c1"])
    _children(client, "c1", [])
    client.when("POST", f"{URL}/session/c1/abort", status=500)
    client.when("POST", f"{URL}/session/ses_oc1/abort", body="true")
    got = be.stop(repo, "L1", agent="L1")
    assert got.exit == O.FAIL and list(got.data["failed"]) == ["c1"]
    assert got.data["aborted"] == ["ses_oc1"]
    assert [c.url for c in client.calls if c.method == "POST"] == [
        f"{URL}/session/c1/abort",
        f"{URL}/session/ses_oc1/abort",
    ]


def test_a_failing_children_request_does_not_stop_the_rest_of_the_walk(repo):
    _lane(repo)
    be, client = _be()
    _children(client, "ses_oc1", ["c1", "c2"])
    client.when("GET", f"{URL}/session/c1/children", status=500)
    _children(client, "c2", [])
    client.when("POST", f"{URL}/session/", prefix=True, body="true")
    got = be.stop(repo, "L1", agent="L1")
    assert got.exit == O.FAIL and list(got.data["failed"]) == ["children of c1"]
    assert got.data["aborted"] == ["c2", "c1", "ses_oc1"]


def test_the_walk_makes_no_request_after_the_cap_is_hit(repo):
    _lane(repo)
    _cfg(repo, http_max_children=1)
    be, client = _be()
    _children(client, "ses_oc1", ["c1", "c2"])
    _children(client, "c1", ["g1"])
    client.when("POST", f"{URL}/session/", prefix=True, body="true")
    be.stop(repo, "L1", agent="L1")
    assert [c.url for c in client.calls if c.method == "GET"] == [f"{URL}/session/ses_oc1/children"]


# -- status, report, logs -------------------------------------------------------------------
def test_status_reads_the_busy_map_and_an_absent_session_is_idle(repo):
    _lane(repo)
    be, client = _be()
    client.when(
        "GET", f"{URL}/session/status", body=json.dumps({"ses_oc1": {"type": "busy"}}), once=True
    )
    _children(client, "ses_oc1", ["c1"])
    got = be.status(repo, "L1", agent="L1")
    assert got.exit == O.OK and got.data["state"] == "busy" and got.data["children"] == ["c1"]
    client.when("GET", f"{URL}/session/status", body="{}")
    assert be.status(repo, "L1", agent="L1").data["state"] == "idle"


def test_report_is_the_last_assistant_text_with_cost_and_tokens(repo):
    _lane(repo)
    be, client = _be()
    msgs = [
        {"info": {"role": "user"}, "parts": [{"type": "text", "text": "do it"}]},
        {"info": {"role": "assistant", "cost": 0.5, "tokens": {"input": 10, "output": 5}},
         "parts": [{"type": "text", "text": "first"}, {"type": "tool"}]},
        {"info": {"role": "assistant", "cost": 0.25, "tokens": {"input": 4, "output": 1}},
         "parts": [{"type": "text", "text": "final answer"}]},
    ]  # fmt: skip
    client.when("GET", f"{URL}/session/ses_oc1/message", body=json.dumps(msgs))
    got = be.report(repo, "L1", agent="L1")
    assert got.exit == O.OK and got.data["text"] == "final answer"
    assert got.data["cost"] == pytest.approx(0.75) and got.data["tokens"] == 20


def test_logs_are_the_sessions_events_from_a_bounded_read(repo):
    _lane(repo)
    _cfg(repo, http_url=URL, http_events_max_bytes=4096)
    be, client = _be()
    client.when("GET", f"{URL}/event", body=SSE)
    got = be.logs(repo, "L1", agent="L1")
    assert got.exit == O.OK
    assert client.calls[0].max_bytes == 4096
    types = [e["type"] for e in got.data["events"]]
    assert "session.idle" in types and "server.connected" not in types  # only this session
    assert got.data["state"] == "idle"


def test_logs_with_no_events_in_the_window_say_so(repo):
    _lane(repo)
    client = FakeHttpClient().when("GET", f"{URL}/event", raises="timeout")
    be = LBH.HttpSessionBackend(client=client, env=FakeEnv())
    got = be.logs(repo, "L1", agent="L1")
    assert got.exit == O.NOTHING and "no events" in got.reason and got.data["unavailable"]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("", O.NOTHING),
        (": keepalive\n\n", O.NOTHING),
        ("<html>login</html>", O.FAIL),
        ("data: {not json\n\n", O.FAIL),
        ("data: [1]\n\n", O.FAIL),
        ("Bad Gateway", O.FAIL),
        ("Unauthorized", O.FAIL),
        ("error: upstream connect timeout", O.FAIL),
        ('{"error":"unauthorized"}', O.FAIL),
        ('data: {"error":"unauthorized"}\n\n', O.FAIL),
        ('event: error\ndata: {"detail":"Not authenticated"}\n\n', O.FAIL),
        ('data: {"type":"error","error":"unauthorized"}\n\n', O.FAIL),
        ('data: {"detail":"Not authenticated"}\n\n', O.FAIL),
        ('data: {"ready":true}\n\n', O.NOTHING),
        ('data: {"type":"server.connected"}\n\n', O.NOTHING),
        ('data: {"properties":{"sessionID":"other"}}\n\n', O.NOTHING),
    ],
)
def test_logs_bad_bodies_fail(repo, body, expected):
    """B-http-session-logs-invalid-frames-as-empty."""
    _lane(repo)
    be, client = _be()
    client.when("GET", f"{URL}/event", body=body)
    got = be.logs(repo, "L1", agent="L1")
    assert got.exit == expected
    if expected == O.FAIL:
        assert "dropped" in got.reason


# -- the knobs ------------------------------------------------------------------------------
def test_the_knobs_exist_and_the_default_is_loopback_without_a_remote_pass():
    lanes = Config().lanes
    assert lanes.http_url == ""  # never a guessed address
    assert lanes.http_allow_remote is False
    assert (
        lanes.http_timeout_s > 0 and lanes.http_events_max_bytes > 0 and lanes.http_max_children > 0
    )
    assert lanes.http_user == "" and lanes.http_password_env and lanes.http_routes == []


def test_the_service_names_no_agent():
    src = Path(HS.__file__).read_text() + Path(LBH.__file__).read_text()
    for name in ("claude", "codex", "gemini", "kilo", "opencode", "copilot"):
        assert f'"{name}"' not in src and f"'{name}'" not in src


def test_malformed_replies_are_failures_not_idle_or_empty(repo):
    _lane(repo)
    be, client = _be()
    client.when("GET", f"{URL}/session/status", body="<html>login</html>")
    _children(client, "ses_oc1", [])
    got = be.status(repo, "L1", agent="L1")
    assert got.exit == O.FAIL and "status" in got.reason
    client2 = FakeHttpClient().when("GET", f"{URL}/session/ses_oc1/children", body='{"error":"x"}')
    got = LBH.HttpSessionBackend(client=client2, env=FakeEnv()).unblock(repo, "L1", agent="L1")
    assert got.exit == O.FAIL and list(got.data["failed"]) == ["children of ses_oc1"]
    client3 = FakeHttpClient().when("GET", f"{URL}/session/ses_oc1/message", body="oops")
    assert (
        LBH.HttpSessionBackend(client=client3, env=FakeEnv()).report(repo, "L1", agent="L1").exit
        == O.FAIL
    )


def test_an_empty_injected_env_is_not_replaced_by_the_real_one(repo, monkeypatch):
    _lane(repo)
    _cfg(repo, http_user="u", http_password_env="LANE_PW")
    monkeypatch.setenv("LANE_PW", SECRET)
    be, client = _be({})
    client.when("POST", f"{URL}/session/ses_oc1/prompt_async", status=204)
    be.steer(repo, "L1", "hi", agent="L1")
    assert "Authorization" not in client.calls[0].headers


def test_hardening_of_events_routes_and_sse():
    assert HS.summarize([{"type": None, "properties": {"sessionID": "s"}}], "s")["events"] == 1
    assert HS.event_session({"type": None}) == ""
    _, bad = HS.routes_from(["prompt=POST /session/prompt", "status=GET /s/{id}"])
    assert len(bad) == 2
    assert [e["n"] for e in HS.parse_sse('data: {"n":1}\r\rdata: {"n":2}\r\r')[0]] == [1, 2]


def test_a_timeout_is_told_by_its_kind_not_by_words_in_the_url(repo):
    _lane(repo)
    _cfg(repo, http_url="http://127.0.0.1:1/timeout-path")
    client = FakeHttpClient().when("GET", None, prefix=True, raises="connection")
    got = LBH.HttpSessionBackend(client=client, env=FakeEnv()).logs(repo, "L1", agent="L1")
    assert got.data["unavailable"] and got.data["error_kind"] == "connection"
    assert "no events" not in got.reason


def test_requests_refuse_cross_origin_redirects_and_a_redirect_answer_is_a_failure(repo):
    _lane(repo)
    _cfg(repo, http_url=URL, http_user="op", http_password_env="LANE_PW")
    be, client = _be({"LANE_PW": SECRET})
    client.when("POST", f"{URL}/session/ses_oc1/prompt_async", status=307)
    got = be.steer(repo, "L1", "hi", agent="L1")
    assert got.exit == O.FAIL and "307" in got.reason and SECRET not in repr(got)
    assert client.calls and all(c.redirects == "same-origin" for c in client.calls)


def test_a_url_with_userinfo_is_refused_and_never_echoed(repo):
    _lane(repo)
    _cfg(repo, http_url="http://op:hunter2@127.0.0.1:4096/")
    be, client = _be()
    got = be.steer(repo, "L1", "hi", agent="L1")
    assert got.exit == O.REFUSED and "http_password_env" in got.reason
    assert client.calls == []
    assert "hunter2" not in repr(got) and "hunter2" not in repr(got.data)


def test_outcomes_name_the_server_by_host_and_port_only(repo):
    _lane(repo)
    _cfg(repo, http_url="http://127.0.0.1:4096/base?token=qs-secret")
    client = FakeHttpClient().when(None, None, prefix=True, raises="connection")
    be = LBH.HttpSessionBackend(client=client, env=FakeEnv())
    got = be.steer(repo, "L1", "hi", agent="L1")
    assert "127.0.0.1:4096" in got.reason and "qs-secret" not in repr(got)
    _cfg(repo, http_url="https://agents.example.com/p?token=qs-secret")
    got = be.steer(repo, "L1", "hi", agent="L1")
    assert got.exit == O.REFUSED and "agents.example.com:443" in got.reason
    assert "qs-secret" not in repr(got)


def test_server_label_brackets_ipv6_and_has_userinfo_fails_closed_on_an_unparsable_address():
    from ddflow.adapters import http as H

    assert H.server_label("http://[::1]:8080/x?y=1") == "[::1]:8080"
    assert H.server_label("http://user:pw@127.0.0.1:9/") == "127.0.0.1:9"
    for bad in ("http://alice:s3cret@[::1/", "//alice:s3cret@[::1/", "http:\n//alice:s3cret@[::1/"):
        assert H.has_userinfo(bad)  # urlsplit raises: an "@" in it is still taken as userinfo
    assert H.has_userinfo("http://alice@host:1/") and not H.has_userinfo("http://h:1/a@b")
