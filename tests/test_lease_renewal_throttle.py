"""B7db9dbf0f6: lease heartbeats are written at most once per window; the rest is liveness
carried by an uncommitted local file, and every reader of this clone still sees the lease live."""

from __future__ import annotations

import time as _time

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import leases as L
from ddflow.services.leaseclock import localize

T0 = 1_800_000_000.0


def _beat(repo, monkeypatch, *, every_s: float, n: int):
    log = EventLog(repo, "holder")
    clock = {"t": T0}
    monkeypatch.setattr(_time, "time", lambda: clock["t"])
    cfg = Config.load(repo)
    log.append("task.added", "T1", {"title": "t", "globs": ["a.py"]})
    L.acquire(log, cfg, "T1", holder="holder")
    for _ in range(n):
        clock["t"] += every_s
        assert L.renew(log, "T1", "holder")
    return log, clock


def _renewals(log) -> int:
    return len([e for e in log.read_all() if e.kind == "lease.renewed"])


def test_renewal_events_per_hour_are_bounded_at_the_default_window(repo, monkeypatch):
    """A hook heartbeat every 20 s for an hour: the default writes about one per 10 minutes."""
    log, _ = _beat(repo, monkeypatch, every_s=20, n=180)
    assert _renewals(log) <= 10  # the claim's own + one per window, never one per 2 minutes (30)


def test_lease_stays_live_for_this_clone_between_written_renewals(repo, monkeypatch):
    _log, clock = _beat(repo, monkeypatch, every_s=20, n=50)
    other_lane = EventLog(repo, "lane-b")  # another reader of the same clone
    lease = (
        localize(fold(other_lane.read_all(), strict=False), other_lane, clock["t"])
        .items["T1"]
        .lease
    )
    assert lease.renewed_at == clock["t"]  # the last heartbeat, not the last written one
    assert lease.live(clock["t"])


def test_a_silent_holder_still_expires(repo, monkeypatch):
    log, clock = _beat(repo, monkeypatch, every_s=20, n=60)
    cfg = Config.load(repo)
    later = clock["t"] + cfg.lease.ttl_s + cfg.lease.grace_s + 1
    lease = localize(fold(log.read_all(), strict=False), log, later).items["T1"].lease
    assert not lease.live(later, cfg.lease.grace_s)


def test_an_observer_without_the_local_file_never_sees_a_kept_lease_expired(repo, monkeypatch):
    log, clock = _beat(repo, monkeypatch, every_s=20, n=180)
    cfg = Config.load(repo)
    bare = fold(log.read_all(), strict=False).items["T1"].lease  # shards copied, no local state
    assert bare.live(clock["t"], cfg.lease.grace_s)


def test_a_liveness_file_that_cannot_be_written_falls_back_to_an_event(repo, monkeypatch):
    from ddflow.services import leaseclock

    log, clock = _beat(repo, monkeypatch, every_s=20, n=1)
    before = _renewals(log)
    monkeypatch.setattr(leaseclock, "note_live", lambda *a, **k: False)
    clock["t"] += 20
    assert L.renew(log, "T1", "holder")
    assert _renewals(log) == before + 1


def test_the_local_window_never_exceeds_a_third_of_the_ttl():
    from ddflow.services.logcoalesce import local_window

    c = Config()
    c.lease.ttl_s, c.lease.renew_log_local_s = 60, 600
    c.lease.heartbeat_s, c.lease.grace_s, c.lease.renew_log_min_s = 40, 120, 120
    assert local_window(c) == 20
    c.lease.renew_log_local_s = 0
    assert local_window(c) == 40  # falls back to the pre-throttle window
    c.lease.renew_log_min_s = 0
    assert local_window(c) == 0  # every heartbeat is written


def test_the_local_window_keeps_the_write_hook_snapshot_fresh():
    from ddflow.services.logcoalesce import local_window

    c = Config()
    c.lease.ttl_s, c.lease.renew_log_local_s = 1800, 600
    c.locks.snapshot_max_age_s = 300
    assert local_window(c) == 150
    c.locks.snapshot = False
    assert local_window(c) == 600


def test_a_zero_cap_writes_every_heartbeat_and_off_falls_back():
    from ddflow.services.logcoalesce import local_window

    c = Config()
    c.locks.snapshot_max_age_s = 1  # half of it rounds to 0: every heartbeat is written
    assert local_window(c) == 0
    c.lease.renew_log_local_s = 0  # explicitly off: the pre-throttle window
    assert local_window(c) == 120


def test_the_cap_follows_the_ttl_the_lease_was_granted_with(repo, monkeypatch):
    """Granted at a 60 s TTL, then the config TTL is raised: the window stays a third of 60."""
    cfg = Config.load(repo)
    log = EventLog(repo, "holder")
    clock = {"t": T0}
    monkeypatch.setattr(_time, "time", lambda: clock["t"])
    cfg.lease.ttl_s = 60
    log.append("task.added", "T1", {"title": "t", "globs": ["a.py"]})
    L.acquire(log, cfg, "T1", holder="holder")
    monkeypatch.setattr(Config, "load", classmethod(lambda cls, *_a, **_k: Config()))  # ttl 1800
    for _ in range(40):
        clock["t"] += 5
        assert L.renew(log, "T1", "holder")
    events = log.read_all()
    assert (
        len([e for e in events if e.kind == "lease.renewed"]) <= 40 * 5 // 20 + 2
    )  # ~one per 20 s
    bare = fold(events, strict=False).items["T1"].lease  # an observer without the liveness file
    assert bare.live(clock["t"])  # at the 600 s window it would read expired on its 60 s TTL


def test_turning_the_local_window_off_restores_the_pre_throttle_window_on_a_short_ttl(
    repo, monkeypatch
):
    cfg = Config.load(repo)
    cfg.lease.ttl_s = 60
    cfg.lease.renew_log_local_s = 0
    cfg.lease.heartbeat_s = 600
    cfg.lease.grace_s = 600
    cfg.lease.renew_log_min_s = 120
    monkeypatch.setattr(Config, "load", classmethod(lambda cls, *_a, **_k: cfg))
    log = EventLog(repo, "holder")
    clock = {"t": T0}
    monkeypatch.setattr(_time, "time", lambda: clock["t"])
    log.append("task.added", "T1", {"title": "t", "globs": ["a.py"]})
    L.acquire(log, cfg, "T1", holder="holder")
    for _ in range(30):
        clock["t"] += 5  # 150 s: a 60 s TTL's third would write ~7, the 120 s window 1
        assert L.renew(log, "T1", "holder")
    assert _renewals(log) <= 2


def test_a_kept_heartbeat_after_a_lane_end_is_a_newer_epoch():
    """last written beat < lane.ended < kept (local) beat: the lane is not proven ended."""
    from types import SimpleNamespace

    from ddflow.core.clock import epoch
    from ddflow.services.lanes import ledger as LG

    f = LG._Facts(beat_ts="2026-12-07T00:00:00.000000Z", claims={"T1": 1})
    end_ts = "2026-12-07T00:10:00.000000Z"
    end = (end_ts, {"item": "T1", "class": "ended"})
    assert LG._proven_run_end(f, end, "T1")  # only the written beat: the end stands
    lease = SimpleNamespace(renewed_at=epoch(end_ts) + 60, _written_at=epoch(f.beat_ts))
    kept = LG._kept_beat(SimpleNamespace(lease=lease))
    assert kept > epoch(end_ts)
    assert not LG._proven_run_end(f, end, "T1", kept_beat=kept)
    assert LG._kept_beat(SimpleNamespace(lease=SimpleNamespace(renewed_at=5.0))) == 0.0


def test_the_overlay_follows_a_state_kept_across_reads(repo, monkeypatch):
    """A State retained between reads gets each newer kept heartbeat, never a latched first one."""
    log, clock = _beat(repo, monkeypatch, every_s=20, n=3)
    st = fold(log.read_all(), strict=False)
    first = localize(st, log, clock["t"]).items["T1"].lease.renewed_at
    clock["t"] += 20
    assert L.renew(log, "T1", "holder")
    again = localize(st, log, clock["t"]).items["T1"].lease.renewed_at
    assert again == clock["t"] > first


def test_the_written_renewal_stays_pinned_across_kept_heartbeats(repo, monkeypatch):
    """`_written_at` is the record's renewal: later kept beats must not move the window start."""
    log, clock = _beat(repo, monkeypatch, every_s=100, n=1)
    st = fold(log.read_all(), strict=False)
    lease = localize(st, log, clock["t"]).items["T1"].lease
    written = getattr(lease, "_written_at", lease.renewed_at)
    for _ in range(4):
        clock["t"] += 100
        assert L.renew(log, "T1", "holder")
        lease = localize(st, log, clock["t"]).items["T1"].lease
    assert lease.renewed_at == clock["t"]
    assert getattr(lease, "_written_at", lease.renewed_at) == written


def test_a_new_written_renewal_replaces_the_previous_overlay_clock(repo, monkeypatch):
    log, clock = _beat(repo, monkeypatch, every_s=100, n=3)
    st = fold(log.read_all(), strict=False)
    localize(st, log, clock["t"])
    overlaid = st.items["T1"].lease
    assert hasattr(overlaid, "_written_at")
    previous_written = overlaid._written_at
    before = _renewals(log)

    clock["t"] += 700  # a later written renewal lands beyond the local window
    assert L.renew(log, "T1", "holder")
    assert _renewals(log) == before + 1
    st = fold(log.read_all(), strict=False)
    lease = localize(st, log, clock["t"]).items["T1"].lease
    latest_written = max(
        e.data["at"] for e in log.read_all() if e.kind == "lease.renewed" and "at" in e.data
    )
    assert latest_written > previous_written
    assert getattr(lease, "_written_at", lease.renewed_at) == latest_written
