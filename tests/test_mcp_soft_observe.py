"""What the shim learned of each client is told: `harness show` and `doctor`
(SU-observe-client-capability). Every row is written by `Observations`, as the shim writes it."""

from __future__ import annotations

import dataclasses
import datetime
import json

import pytest

from ddflow.api.harness import harness_show
from ddflow.api.reporting import mcpfresh as MF
from ddflow.mcpshim import announce as A
from ddflow.mcpshim import clients as C
from ddflow.mcpshim import clientstore as CS
from ddflow.mcpshim import observe as OB

GOVERNS = ("ddflow/mcpshim/observe.py",)
TODAY = datetime.date.today().toordinal()
CC = {"name": "claude-code", "version": "2.1.400"}  # its table row is verified from 2.1.296 on
OLD_CC = {"name": "claude-code", "version": "2.0.1"}  # the row says nothing of this one


@pytest.fixture
def repo(tmp_path):
    (tmp_path / ".ddflow").mkdir()
    return tmp_path


def seen(repo, day=None, **kw):
    store = CS.FileStore(CS.path(repo), today=(lambda: day) if day else None)
    return A.Observations(store, **kw)


def shown(repo, which):
    lines = harness_show(repo, which).data["message"].splitlines()
    return next((ln for ln in lines if ln.strip().startswith("observed")), "")


def notes(repo):
    return [n for n in MF._doctor_notes(repo) if "list" in n and "client" in n]


def test_show_says_what_was_seen_of_the_agent_on_this_machine(repo):
    seen(repo).listen(CC)
    seen(repo).refetched({"name": "kilo", "version": "9.9"})
    got = shown(repo, "claude")
    assert "honours" in got and "2.1.400" in got and "subscribed" in got
    assert "9.9" not in got, "another agent's row"


def test_show_says_nothing_when_nothing_was_seen(repo):
    assert harness_show(repo, "claude").exit == 0
    assert shown(repo, "claude") == ""


def test_show_names_the_newest_few_and_counts_the_rest(repo):
    for i in range(6):
        seen(repo, TODAY - i).listen({"name": "claude-code", "version": f"2.1.40{i}"})
    got = shown(repo, "claude")
    assert "2.1.400" in got and "2.1.402" in got and "2.1.405" not in got
    assert "+3 more" in got


def test_show_counts_a_qwen_session_client_as_qwen(repo):
    """Its name carries the server's name, so no table row matches it."""
    seen(repo).refetched({"name": "qwen-cli-mcp-client-ddflow", "version": "0.0.1"})
    assert "honours" in shown(repo, "qwen")


def test_a_client_that_only_looks_like_qwen_is_not_counted(repo):
    seen(repo).refetched({"name": "my-qwen-cli-mcp-client-ddflow", "version": "0.0.1"})
    assert shown(repo, "qwen") == ""


def test_a_damaged_store_is_no_observation(repo):
    CS.path(repo).parent.mkdir(parents=True)
    CS.path(repo).write_text(
        '{"form": 1, "rows": {"not json": {"state": "honours", "day": 9999999}}}'
    )
    assert shown(repo, "claude") == "" and notes(repo) == []


@pytest.mark.parametrize(
    "key", [{"claude-code": 0, "2.1.400": 0}, "ab", ["claude-code"], ["claude-code", 7], 5, None]
)
def test_a_key_the_shim_never_writes_is_left_out(repo, key):
    row = {"state": None, "basis": "observed", "sessions": ["s1", "s2"], "day": TODAY}
    CS.path(repo).parent.mkdir(parents=True)
    CS.path(repo).write_text(json.dumps({"form": 1, "rows": {json.dumps(key): row}}))
    assert OB.read(repo, max_rows=64, max_age_days=90) == []
    assert shown(repo, "claude") == "" and notes(repo) == []


def test_doctor_names_a_client_that_goes_against_its_trusted_row(repo):
    for s in ("s1", "s2"):
        seen(repo).silent(CC, s)
    assert seen(repo).state(CC) is None, "the row stands"
    (note,) = notes(repo)
    assert "claude-code" in note and "2.1.400" in note and "2 sessions" in note


def test_doctor_names_a_client_that_stopped_listing_again(repo):
    seen(repo).listen(CC)
    for s in ("s1", "s2"):
        seen(repo).silent(CC, s)
    assert seen(repo).state(CC) == "honours", "the row and what was seen stand"
    assert "2.1.400" in notes(repo)[0]
    got = shown(repo, "claude")
    assert "it subscribed to the change" in got and "silent in 2 session(s)" in got


def test_a_silence_from_before_the_client_subscribed_counts_too(repo):
    seen(repo).silent(CC, "s1")  # told without a subscription
    seen(repo).listen(CC)
    assert notes(repo) == []
    seen(repo).silent(CC, "s2")
    assert "2 sessions" in notes(repo)[0] and seen(repo).state(CC) == "honours"


def test_silence_after_a_refetch_says_nothing_of_a_client_nobody_vouched_for(repo):
    other = {"name": "a-client-nobody-has-heard-of", "version": "1"}
    seen(repo).refetched(other)
    for s in ("s1", "s2"):
        seen(repo).silent(other, s)
    assert seen(repo).raw(other)["sessions"] == [] and notes(repo) == []


def test_one_silent_session_is_no_contradiction_yet(repo):
    for _ in range(3):
        seen(repo).silent(CC, "s1")
    assert notes(repo) == []


def test_a_later_refetch_takes_the_contradiction_back(repo):
    for s in ("s1", "s2"):
        seen(repo).silent(CC, s)
    seen(repo).refetched(CC)
    assert notes(repo) == []


def test_an_ignoring_client_nobody_vouched_for_is_no_contradiction(repo):
    other = {"name": "a-client-nobody-has-heard-of", "version": "1"}
    for s in ("s1", "s2"):
        seen(repo).silent(other, s)
    assert seen(repo).state(other) == "ignores"
    assert notes(repo) == []


def test_silence_counts_for_a_version_the_row_does_not_vouch_for(repo):
    for s in ("s1", "s2"):
        seen(repo).silent(OLD_CC, s)
    assert seen(repo).state(OLD_CC) == "ignores"
    assert notes(repo) == []


def test_a_row_that_only_reports_say_is_right_does_not_vouch(repo, monkeypatch):
    row = dataclasses.replace(C.lookup(CC), source="reported")
    monkeypatch.setattr(C, "lookup", lambda _info: row)
    for s in ("s1", "s2"):
        seen(repo).silent(CC, s)
    assert seen(repo).state(CC) == "ignores"


def test_the_old_name_of_qwen_is_still_qwen(repo):
    for s in ("s1", "s2"):
        seen(repo).silent({"name": "qwen-code-mcp-client", "version": "0.0.1"}, s)
    assert "ignores" in shown(repo, "qwen") and "2 session" in shown(repo, "qwen")


def test_what_was_seen_too_long_ago_is_not_told(repo):
    (repo / ".ddflow" / "config.toml").write_text("[mcp]\nobserve_cache_days = 10\n")
    seen(repo, TODAY - 11).listen(CC)
    assert shown(repo, "claude") == ""
    seen(repo, TODAY - 9).listen(CC)
    assert "2.1.400" in shown(repo, "claude")


def test_doctor_names_a_few_silent_clients_and_counts_the_rest(repo):
    for i in range(5):
        for s in ("s1", "s2"):
            seen(repo).silent({"name": "claude-code", "version": f"2.1.40{i}"}, s)
    got = [n for n in MF._doctor_notes(repo) if "list" in n]
    assert len(got) == 4 and got[-1].startswith("+2 more")


def test_with_the_store_off_nothing_is_read(repo):
    seen(repo).listen(CC)
    (repo / ".ddflow" / "config.toml").write_text("[mcp]\nobserve_cache_rows = 0\n")
    assert shown(repo, "claude") == ""


def test_the_project_decides_after_how_many_sessions(repo):
    (repo / ".ddflow" / "config.toml").write_text("[mcp]\nobserve_silent_sessions = 3\n")
    for s in ("s1", "s2"):
        seen(repo, silent_sessions=3).silent(CC, s)
    assert notes(repo) == []
    seen(repo, silent_sessions=3).silent(CC, "s3")
    assert len(notes(repo)) == 1


def test_the_shim_does_not_load_the_reader():
    """The shim stays small: only `harness show` and `doctor` read it this way."""
    import subprocess
    import sys

    code = "import sys, ddflow.mcpshim.shim; sys.exit('ddflow.mcpshim.observe' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
    assert OB.SHOWN == 3
