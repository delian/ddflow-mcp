"""The controller registry (CM-ctl-kinds): who the control sessions of one clone are.

Two fake sessions, one discovered by its harness and one declared by name, register, beat,
end and survive a restart with the same id. Everything runs on a temporary log.
"""

from __future__ import annotations

import time

import pytest

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.core.model import fold, known_kinds
from ddflow.infra import procowner as PO
from ddflow.infra.log import EventLog
from ddflow.services import controllers as CT

KINDS = ("controller.started", "controller.heartbeat", "controller.ended", "controller.handed_off")


def _instance(session, *, boot="boot-1", pid=4242, start="100", kind=PO.Instance):
    return kind(session, boot, "pid:[1]", "box", pid, start)


def _discovered(**over):
    return CT.bind(_instance("sess-native", **over), clone="c1", harness="alpha", lane="a-lane")


def _declared(**over):
    here = _instance("control-east", kind=PO.DeclaredParent, **over)
    return CT.bind(here, clone="c1", harness="beta", lane="b-lane")


@pytest.fixture
def log(tmp_path):
    return EventLog(tmp_path, agent_id="a-lane")


@pytest.fixture
def clock():
    return FakeClock(wall=time.time())


def _kinds(log):
    return [e.kind for e in log.read_all() if e.kind.startswith("controller.")]


def test_the_four_kinds_are_known_and_a_strict_fold_reads_them(log, clock):
    assert set(KINDS) <= set(known_kinds())
    a = CT.register(log, _discovered(), via="hook")
    b = CT.register(log, _declared(), via="claim")
    clock.advance(1000)
    CT.beat(log, _discovered(), every_s=600, via="hook", clock=clock)
    log.append(CT.HANDED_OFF, a.id, {"to": b.id, "reason": "rotation"})
    CT.end(log, b.id, reason="done")
    fold(log.read_all(), strict=True)
    assert set(_kinds(log)) == set(KINDS)


def test_a_discovered_and_a_declared_session_get_their_own_stable_ids(log):
    a, b = CT.register(log, _discovered(), via="hook"), CT.register(log, _declared(), via="claim")
    assert a.id != b.id
    assert (a.source, a.ref) == ("harness", "sess-native")
    assert (b.source, b.ref) == ("declared", "control-east")
    assert (a.harness, a.clone, a.host, a.role) == ("alpha", "c1", "box", "control")


def test_a_restart_keeps_the_id_and_records_the_new_process(log, clock):
    first = [CT.register(log, b, via="hook") for b in (_discovered(), _declared())]
    after = [
        CT.beat(log, make(boot="boot-2", pid=77, start="900"), every_s=600, via="hook", clock=clock)
        for make in (_discovered, _declared)
    ]
    assert [c.id for c in after] == [c.id for c in first]
    # A new process is written at once, however recent the last beat: its pid must be judged.
    assert [(c.boot_id, c.pid) for c in after] == [("boot-2", 77), ("boot-2", 77)]
    assert _kinds(log).count("controller.heartbeat") == 2
    assert set(CT.registry(log.read_all())) == {c.id for c in first}


def test_heartbeats_are_throttled(log, clock):
    CT.beat(log, _discovered(), every_s=600, via="hook", clock=clock)
    for _ in range(5):
        CT.beat(log, _discovered(), every_s=600, via="hook", clock=clock)
    assert _kinds(log) == ["controller.started"]
    clock.advance(601)
    CT.beat(log, _discovered(), every_s=600, via="hook", clock=clock)
    assert _kinds(log) == ["controller.started", "controller.heartbeat"]


def test_a_declared_session_is_not_news_for_every_new_launcher_process(log, clock):
    """Its pid is the launching shell's, another one per call: that must not defeat the
    throttle. A reboot is news."""
    CT.beat(log, _declared(), every_s=600, via="hook", clock=clock)
    CT.beat(log, _declared(pid=5000, start="7"), every_s=600, via="hook", clock=clock)
    assert _kinds(log) == ["controller.started"]
    CT.beat(log, _declared(boot="boot-2"), every_s=600, via="hook", clock=clock)
    assert _kinds(log) == ["controller.started", "controller.heartbeat"]


def test_registering_twice_writes_once(log):
    CT.register(log, _discovered(), via="hook")
    CT.register(log, _discovered(), via="claim")
    assert _kinds(log) == ["controller.started"]


def test_end_then_a_later_beat_reopens_the_same_controller(log, clock):
    c = CT.register(log, _discovered(), via="hook")
    assert CT.end(log, c.id, reason="session closed").state == "ended"
    assert CT.end(log, c.id, reason="again") is None
    again = CT.beat(log, _discovered(), every_s=600, via="hook", clock=clock)
    assert (again.id, again.state) == (c.id, "running")


def test_a_handed_off_controller_is_retired_for_good(log, clock):
    old, new = CT.register(log, _discovered(), via="hook"), CT.register(log, _declared(), via="x")
    log.append(CT.HANDED_OFF, old.id, {"to": new.id, "reason": "rotation"})
    done = CT.registry(log.read_all())[old.id]
    assert (done.state, done.successor) == ("handed_off", new.id)
    clock.advance(10_000)
    # The rotated-out session still calls: it is not revived, and nothing is written for it.
    before = len(log.read_all())
    still = CT.beat(log, _discovered(), every_s=600, via="hook", clock=clock)
    assert still.state == "handed_off" and len(log.read_all()) == before
    assert CT.end(log, old.id, reason="x") is None


def test_end_of_an_unknown_controller_is_refused(log):
    with pytest.raises(CT.RegistryError):
        CT.end(log, "C-nobody", reason="x")


def test_an_mcp_connection_binds_when_there_is_no_session(log):
    b = CT.bind(None, clone="c1", harness="", lane="a-lane", connection="conn-7")
    assert (CT.register(log, b, via="mcp").source, b.ref) == ("mcp", "conn-7")
    assert CT.bind(None, clone="c1", harness="", lane="a-lane") is None


def test_the_id_depends_on_the_clone_and_source_not_on_the_process():
    assert CT.controller_id(_discovered()) == CT.controller_id(_discovered(pid=1, start="2"))
    other = CT.bind(_instance("sess-native"), clone="c2", harness="alpha", lane="a-lane")
    assert CT.controller_id(other) != CT.controller_id(_discovered())
    named = CT.bind(
        _instance("sess-native", kind=PO.DeclaredParent), clone="c1", harness="", lane="a-lane"
    )
    assert CT.controller_id(named) != CT.controller_id(_discovered())


def test_the_registry_names_every_lane_a_controller_called_from(log, clock):
    CT.beat(log, _discovered(), every_s=600, via="hook", clock=clock)
    other = CT.bind(_instance("sess-native"), clone="c1", harness="alpha", lane="c-lane")
    # A first call from another lane is news even inside the throttle window.
    got = CT.beat(log, other, every_s=600, via="hook", clock=clock)
    assert got.lanes == ("a-lane", "c-lane")
    CT.beat(log, other, every_s=600, via="hook", clock=clock)
    CT.beat(log, _discovered(), every_s=600, via="hook", clock=clock)
    assert _kinds(log) == ["controller.started", "controller.heartbeat"]


def _lane(n, **over):
    return CT.bind(_instance("sess-native", **over), clone="c1", harness="alpha", lane=f"lane-{n}")


def test_many_lanes_settle_and_the_record_is_bounded(log, clock):
    """Past the bound a new lane is no news: it waits for a due heartbeat, so a session that
    calls from any number of lanes writes a bounded record and a throttled log."""
    for _ in range(3):
        for n in range(40):
            got = CT.beat(log, _lane(n), every_s=600, via="hook", clock=clock)
    assert len(_kinds(log)) == CT.LANES_KEPT
    assert len(got.lanes) == CT.LANES_KEPT
    clock.advance(601)
    got = CT.beat(log, _lane(39), every_s=600, via="hook", clock=clock)
    assert len(got.lanes) == CT.LANES_KEPT and got.lanes[-1] == "lane-39"


def test_the_bounds_are_the_callers_to_set(log, clock):
    for n in range(5):
        CT.beat(log, _lane(n), every_s=600, via="hook", clock=clock, lanes_kept=2)
    (c,) = CT.registry(log.read_all(), lanes_kept=2).values()
    assert c.lanes == ("lane-0", "lane-1")
    CT.end(log, c.id, reason="y" * 50, reason_chars=10)
    assert log.read_all()[-1].data["reason"] == "y" * 10


def test_a_partly_observed_process_does_not_defeat_the_throttle(log, clock):
    CT.beat(log, _discovered(), every_s=600, via="hook", clock=clock)
    partial = CT.bind(
        PO.Instance("sess-native", "boot-2", "pid:[1]", "", 4242, "100"),
        clone="c1",
        harness="alpha",
        lane="a-lane",
    )
    for _ in range(4):
        CT.beat(log, partial, every_s=600, via="hook", clock=clock)
    assert _kinds(log) == ["controller.started", "controller.heartbeat"]


def test_a_partial_observation_neither_wipes_nor_flips_the_record(log, clock):
    """A call that could not read the host (or pid) keeps what is known, in either order."""
    CT.beat(log, _discovered(), every_s=600, via="hook", clock=clock)
    blind = CT.bind(
        PO.Instance("sess-native", "boot-1", "", "", 0, ""),
        clone="c1",
        harness="alpha",
        lane="a-lane",
    )
    for _ in range(3):
        CT.beat(log, blind, every_s=600, via="hook", clock=clock)
        CT.beat(log, _discovered(), every_s=600, via="hook", clock=clock)
    assert _kinds(log) == ["controller.started"]
    clock.advance(601)
    got = CT.beat(log, blind, every_s=600, via="hook", clock=clock)
    assert (got.host, got.pid, got.start) == ("box", 4242, "100")


def test_a_reboot_forgets_the_old_process(log, clock):
    CT.beat(log, _discovered(), every_s=600, via="hook", clock=clock)
    rebooted = CT.bind(
        PO.Instance("sess-native", "boot-2", "", "box", 0, ""),
        clone="c1",
        harness="alpha",
        lane="a-lane",
    )
    got = CT.beat(log, rebooted, every_s=600, via="hook", clock=clock)
    assert (got.boot_id, got.pid, got.start) == ("boot-2", 0, "")


@pytest.mark.parametrize(
    ("seen", "expect"),
    [
        (("pid:[1]", 4243, ""), ("pid:[1]", 4243, "")),  # another pid: the old start is not its
        (("pid:[2]", 0, ""), ("pid:[2]", 0, "")),  # another namespace: the old pid means nothing
        (("", 4242, ""), ("pid:[1]", 4242, "100")),  # the same pid, less observed
    ],
)
def test_the_process_facts_stay_one_process(log, clock, seen, expect):
    CT.beat(log, _discovered(), every_s=600, via="hook", clock=clock)
    pidns, pid, start = seen
    here = PO.Instance("sess-native", "boot-1", pidns, "box", pid, start)
    b = CT.bind(here, clone="c1", harness="alpha", lane="a-lane")
    clock.advance(601)
    got = CT.beat(log, b, every_s=600, via="hook", clock=clock)
    assert (got.pidns, got.pid, got.start) == expect


def test_a_first_observed_pid_is_not_another_process(log, clock):
    b = CT.bind(
        PO.Instance("sess-native", "boot-1", "", "box", 0, "100"),
        clone="c1",
        harness="alpha",
        lane="a-lane",
    )
    CT.beat(log, b, every_s=600, via="hook", clock=clock)
    later = PO.Instance("sess-native", "boot-1", "", "box", 42, "")
    b = CT.bind(later, clone="c1", harness="alpha", lane="a-lane")
    got = CT.beat(log, b, every_s=600, via="hook", clock=clock)
    assert (got.pid, got.start) == (42, "100")


def test_another_host_forgets_the_old_process(log, clock):
    CT.beat(log, _discovered(), every_s=600, via="hook", clock=clock)
    moved = PO.Instance("sess-native", "", "", "box-2", 0, "")
    b = CT.bind(moved, clone="c1", harness="alpha", lane="a-lane")
    got = CT.beat(log, b, every_s=600, via="hook", clock=clock)
    assert (got.host, got.pid, got.start, got.pidns) == ("box-2", 0, "", "")
    assert got.boot_id == ""  # nor is the old machine's boot the new one's


def test_the_same_boot_under_another_host_name_is_not_another_machine(log, clock):
    CT.beat(log, _discovered(), every_s=600, via="hook", clock=clock)
    rebooted = PO.Instance("sess-native", "boot-2", "pid:[2]", "", 500, "200")
    CT.beat(log, CT.bind(rebooted, clone="c1", harness="alpha", lane="a-lane"),
            every_s=600, via="h", clock=clock)  # fmt: skip
    renamed = PO.Instance("sess-native", "boot-2", "", "box-2", 0, "")
    b = CT.bind(renamed, clone="c1", harness="alpha", lane="a-lane")
    got = CT.beat(log, b, every_s=600, via="hook", clock=clock)
    assert (got.host, got.pid, got.start, got.pidns) == ("box-2", 500, "200", "pid:[2]")


@pytest.mark.parametrize("recorded", ["100", ""])
def test_a_new_start_time_without_a_pid_never_pairs_with_the_old_pid(log, clock, recorded):
    CT.beat(log, _discovered(start=recorded), every_s=600, via="hook", clock=clock)
    unpaired = _discovered(pid=0, start="200")
    got = CT.beat(log, unpaired, every_s=600, via="hook", clock=clock)
    assert (got.pid, got.start) == (0, "200")
    before = len(log.read_all())
    CT.beat(log, unpaired, every_s=600, via="hook", clock=clock)
    assert len(log.read_all()) == before  # and saying it again is not news


def test_a_host_unread_at_a_reboot_is_not_kept_from_the_old_life(log, clock):
    CT.beat(log, _discovered(), every_s=600, via="hook", clock=clock)

    def seen(boot, pidns, host, pid, start):
        here = PO.Instance("sess-native", boot, pidns, host, pid, start)
        b = CT.bind(here, clone="c1", harness="alpha", lane="a-lane")
        return CT.beat(log, b, every_s=600, via="hook", clock=clock)

    assert seen("boot-2", "pid:[2]", "", 500, "200").host == ""  # box was the old boot's
    got = seen("", "", "box-2", 0, "")
    assert (got.host, got.boot_id, got.pid, got.start) == ("box-2", "boot-2", 500, "200")


def test_a_pid_and_its_start_time_stay_a_pair(log, clock):
    CT.beat(log, _declared(), every_s=600, via="hook", clock=clock)
    clock.advance(601)
    got = CT.beat(log, _declared(pid=5000, start=""), every_s=600, via="h", clock=clock)
    assert (got.pid, got.start) == (5000, "")  # start 100 was the old pid's, not this one's


def test_end_returns_the_record_under_the_callers_bound(log, clock):
    for n in range(20):
        clock.advance(601)
        got = CT.beat(log, _lane(n), every_s=600, via="h", clock=clock, lanes_kept=20)
    done = CT.end(log, got.id, lanes_kept=20)
    assert len(done.lanes) == 20


def test_a_reboot_is_news_even_with_no_known_pid(log, clock):
    CT.beat(log, _declared(pid=0, start=""), every_s=600, via="hook", clock=clock)
    got = CT.beat(log, _declared(boot="boot-2", pid=0, start=""), every_s=600, via="h", clock=clock)
    assert got.boot_id == "boot-2"


def test_a_harness_the_call_could_not_detect_keeps_the_id():
    """The harness is not part of the identity: one hook may detect it and the next not."""
    unknown = CT.bind(_instance("sess-native"), clone="c1", harness="", lane="a-lane")
    assert CT.controller_id(unknown) == CT.controller_id(_discovered())


def test_a_harness_detected_later_is_recorded_and_kept(log, clock):
    def b(harness):
        return CT.bind(_instance("sess-native"), clone="c1", harness=harness, lane="a-lane")

    CT.beat(log, b(""), every_s=600, via="hook", clock=clock)
    assert CT.beat(log, b("alpha"), every_s=600, via="hook", clock=clock).harness == "alpha"
    assert CT.beat(log, b(""), every_s=600, via="hook", clock=clock).harness == "alpha"
    assert [c.harness for c in CT.registry(log.read_all()).values()] == ["alpha"]
    assert _kinds(log) == ["controller.started", "controller.heartbeat"]


def test_authored_text_is_one_bounded_line(log):
    c = CT.register(log, _discovered(), via="hook")
    CT.end(log, c.id, reason="two\nlines " + "y" * 5000)
    reason = log.read_all()[-1].data["reason"]
    assert "\n" not in reason and len(reason) < 1000


def test_a_damaged_record_is_read_as_far_as_it_goes(log):
    log.append("controller.started", "C-odd", {"pid": "nope", "lane": 7})
    log.append("controller.ended", "C-never-started", {})
    seen = CT.registry(log.read_all())
    assert set(seen) == {"C-odd"} and seen["C-odd"].pid == 0
