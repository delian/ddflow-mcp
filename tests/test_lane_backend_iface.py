"""CP-backend-iface: one lane-backend interface (start, steer, report, stop, status), backends as
registry entries, the per-caller start cap, and the automatic session-id foreign id writer.

The cases fail on unfixed code: `ddflow.services.lanes.backend` did not exist, `spawn.max_starts`
did not exist, and a spawned lane's session id was never recorded as a foreign id.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ddflow.api import lane_backend as LB
from ddflow.config import Config
from ddflow.core import outcome as O
from ddflow.infra.log import EventLog
from ddflow.services.lanes import backend as B
from ddflow.services.lanes import foreign_ids as FI
from ddflow.services.lanes import registry as REG
from ddflow.services.spawn import run as R


class Echo(B.BackendBase):
    """A throwaway backend with two verbs; the rest must read `unavailable`."""

    name = "echo"

    def start(self, repo, *, template, item, agent=""):
        return O.ok("echo.start", lane={"id": f"echo-{item}"})

    def status(self, repo, lane, agent=""):
        return O.ok("echo.status", lane={"id": lane})


@pytest.fixture
def echo():
    B.BACKENDS.register(Echo(), "echo")
    yield
    B.BACKENDS.unregister("echo")


def test_the_spawn_engine_is_the_first_backend_and_has_the_full_verb_set():
    be = B.backend_for("spawn")
    assert not isinstance(be, O.Outcome)
    assert be.verbs == frozenset(B.VERBS) - {"steer", "logs"}
    assert "spawn" in B.backends()


def test_a_registered_backend_is_found_and_a_missing_verb_is_unavailable(echo):
    be = B.backend_for("echo")
    assert be.verbs == {"start", "status"}
    assert B.call("echo", "start", "/r", template="t", item="X").data["lane"]["id"] == "echo-X"
    got = B.call("echo", "steer", "/r", lane="L", text="hi")
    assert got.exit == O.NOTHING and "does not support steer" in got.reason
    assert got.data["unavailable"] is True


def test_an_unknown_backend_or_verb_is_unavailable_and_names_the_known_ones():
    got = B.call("nope", "start", "/r", template="t", item="X")
    assert got.exit == O.NOTHING and "spawn" in got.reason
    got = B.call("spawn", "teleport", "/r")
    assert got.exit == O.NOTHING and "start" in got.reason


def test_a_taken_backend_name_with_another_definition_is_refused(echo):
    with pytest.raises(ValueError):
        B.BACKENDS.register(Echo(), "echo")


def test_the_foreign_id_naming_convention_is_valid_for_the_standard_pairs():
    for backend, kind in B.STANDARD_IDS:
        assert FI.problem(backend, kind, "v1") == ""
    assert ("paseo", "agent-id") in B.STANDARD_IDS and ("tmux", "target") in B.STANDARD_IDS
    assert B.foreign("claude", B.SESSION_ID) == ("claude", "session-id")


def _inputs(started, **kw):
    spawn = Config().spawn
    spawn.enabled = True
    spawn.max_starts = kw.pop("max_starts", 0)
    base = {
        "spawn": spawn, "kill_file": "k", "kill_file_present": False, "template": "t", "template_found": True,
        "template_problems": (), "template_budget_usd": 0.0, "approval_reason": "", "item": "X",
        "item_known": True, "caller": "bot", "caller_depth": 0, "started": tuple(started),
    }  # fmt: skip
    return R.Inputs(**base | kw)


def _entry(master, lane="l"):
    return REG.Entry(lane=lane, repo="/r", master=master)


def test_the_start_cap_refuses_a_caller_at_its_cap_and_counts_only_its_own_starts():
    mine = [_entry("bot", f"a{i}") for i in range(2)]
    other = [_entry("other", f"b{i}") for i in range(5)]
    assert not [
        r for r in R.refusals(_inputs(mine + other, max_starts=3)) if r.code == "max_starts"
    ]
    got = [r for r in R.refusals(_inputs(mine + other, max_starts=2)) if r.code == "max_starts"]
    assert len(got) == 1 and "spawn.max_starts" in got[0].reason and "bot" in got[0].reason


def test_no_start_cap_by_default():
    assert Config().spawn.max_starts == 0
    assert not [r for r in R.refusals(_inputs([_entry("bot")] * 50)) if r.code == "max_starts"]


def test_the_spawn_backend_delegates_each_verb_to_the_engine(monkeypatch, repo):
    seen = []
    from ddflow.api import spawn_result as SRES
    from ddflow.api import spawn_run as SR

    monkeypatch.setattr(SR, "run", lambda r, **k: seen.append(("start", k)) or O.ok("spawn"))
    monkeypatch.setattr(
        SR, "stop", lambda r, lane, agent="": seen.append(("stop", lane)) or O.ok("s")
    )
    monkeypatch.setattr(
        SR, "status", lambda r, lane, agent="": seen.append(("status", lane)) or O.ok("s")
    )
    monkeypatch.setattr(
        SRES, "result", lambda r, lane, agent="": seen.append(("report", lane)) or O.ok("s")
    )
    be = B.backend_for("spawn")
    be.start(repo, template="t", item="X", agent="bot")
    be.stop(repo, "L1")
    be.status(repo, "L1")
    be.report(repo, "L1")
    assert seen == [
        ("start", {"template": "t", "item": "X", "agent": "bot"}),
        ("stop", "L1"), ("status", "L1"), ("report", "L1"),
    ]  # fmt: skip
    assert be.steer(repo, "L1", "hi").exit == O.NOTHING


def test_the_session_id_is_recorded_as_a_foreign_id_once(repo):
    from conftest import run_cli

    run_cli(repo, "init")
    log = EventLog(repo, "L1")
    assert LB.record_session(repo, "L1", "claude", "sess-abc123", agent="L1")
    assert LB.record_session(repo, "L1", "claude", "sess-abc123", agent="L1")  # same: a no-op
    got = FI.ledger(log.read_all())["L1"]
    assert [(f.backend, f.kind, f.value) for f in got] == [("claude", "session-id", "sess-abc123")]


def test_a_session_id_that_is_not_a_plain_value_is_skipped_not_raised(repo):
    from conftest import run_cli

    run_cli(repo, "init")
    assert not LB.record_session(repo, "L1", "claude", "has space", agent="L1")
    assert not LB.record_session(repo, "L1", "claude", "", agent="L1")
    assert not LB.record_session(repo, "L1", "Bad Harness!", "s1", agent="L1")


def test_the_tee_records_the_session_once_from_the_started_event(tmp_path):
    from ddflow.api import spawn_supervise as S

    got = []
    ev = SimpleNamespace(seq=1, event="started", fields={"session": "s-1"})
    again = SimpleNamespace(seq=2, event="started", fields={"session": "s-1"})
    driver = SimpleNamespace(events=lambda h, idle=None: iter([ev, again]))
    tee = S.Tee(driver, tmp_path, "L1", 10_000, on_session=got.append)
    list(tee.events(None))
    assert got == ["s-1"]


def test_an_unknown_backend_reports_the_verb_that_was_asked():
    got = B.call("paseo-cli", "stop", "/r", lane="L")
    assert got.exit == O.NOTHING and got.data["verb"] == "stop" and got.kind == "lane.stop"


def test_logs_is_a_verb_a_daemon_backend_can_add_and_a_lane_backend_may_lack(echo):
    assert "logs" in B.VERBS
    assert B.call("echo", "logs", "/r", lane="L").exit == O.NOTHING


def test_an_anonymous_caller_is_not_counted_against_the_start_cap():
    anon = [_entry("", f"a{i}") for i in range(4)]
    assert not [
        r for r in R.refusals(_inputs(anon, max_starts=2, caller="")) if r.code == "max_starts"
    ]
