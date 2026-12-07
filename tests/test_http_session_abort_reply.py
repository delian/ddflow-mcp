"""B-http-session-abort-reply-ignored: HTTP success transport is not abort confirmation."""

from __future__ import annotations

from test_lane_backend_http import URL, _be, _children, _lane

from ddflow.core import outcome as O


def test_only_a_json_true_abort_reply_counts_as_aborted(repo):
    _lane(repo)
    for reply in ("false", "null", "0", "{}", "[]", '"true"', "not-json", ""):
        be, client = _be()
        _children(client, "ses_oc1", ["c1"])
        _children(client, "c1", [])
        client.when("POST", f"{URL}/session/c1/abort", body=reply)
        client.when("POST", f"{URL}/session/ses_oc1/abort", body="true")

        got = be.stop(repo, "L1", agent="L1")

        assert got.exit == O.FAIL, (reply, got)
        assert got.data["aborted"] == ["ses_oc1"], (reply, got)
        assert list(got.data["failed"]) == ["c1"], (reply, got)
        assert [call.url for call in client.calls if call.method == "POST"] == [
            f"{URL}/session/c1/abort",
            f"{URL}/session/ses_oc1/abort",
        ]


def test_unblock_with_no_children_returns_nothing(repo):
    _lane(repo)
    be, client = _be()
    _children(client, "ses_oc1", [])

    got = be.unblock(repo, "L1", agent="L1")

    assert got.exit == O.NOTHING, got
    assert got.data["aborted"] == []
    assert got.data["children_cut"] is False
    assert not got.data.get("unavailable", False)
    assert not [call for call in client.calls if call.method == "POST"]
