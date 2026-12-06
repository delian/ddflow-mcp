"""P-spawn.notify: a spawned lane's end reaches the master that started it, without polling.

The supervisor's ONE `lane.ended` event becomes a change-feed entry (kind `lane`, verb finished,
failed or stalled by its end class), BINDING (the master acts on it), and the doors that already
deliver binding changes (the hook push, the MCP note, the brief) deliver it to the lane's MASTER
only, once, fenced as data and bounded like every other change. No new door, no daemon.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import changefeed as CF
from ddflow.services import hookdoors as HD
from ddflow.services import seen as SN
from ddflow.services.lanes import registry as REG
from ddflow.services.spawn import notify as NT

LANE = "kl-20261127T100000"


class _Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def wall(self) -> float:
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(HD, "CLOCK", c)
    monkeypatch.setattr(SN, "CLOCK", c)
    return c


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".ddflow").mkdir()
    REG.write(
        REG.Entry(
            lane=LANE, repo=str(tmp_path), item="X-1", master="lead", holder=LANE, state="ended"
        )
    )
    return tmp_path


def _end(repo: Path, klass: str = "ok", **over) -> None:
    data = {"lane": LANE, "item": "X-1", "class": klass, "exit_code": 0, "exit_meaning": "success",
            "detail": "", "cost_usd": 0.01, "tokens": 10, **over}  # fmt: skip
    EventLog(repo, LANE).append("lane.ended", "X-1", data)


def test_a_lane_end_is_a_binding_change_named_by_its_class():
    from types import SimpleNamespace as NS

    for klass, verb in (
        ("ok", "finished"), ("crash", "failed"), ("idle_timeout", "stalled"),
        ("transient", "interrupted"), ("unchecked", "ended"), ("", "ended"),
    ):  # fmt: skip
        ev = NS(kind="lane.ended", subject="X-1", agent=LANE, ts="t", lamport=5,
                data={"lane": LANE, "item": "X-1", "class": klass, "exit_meaning": "m"})  # fmt: skip
        e = CF.entry_of(ev)
        assert e.kind == "lane" and e.id == LANE and e.verb == verb and e.binding
        assert "X-1" in e.summary and (klass or "unchecked") in e.summary


def test_the_master_is_told_once_and_nobody_else(repo, clock):
    cfg = Config.load(repo)
    lead, other = EventLog(repo, "lead"), EventLog(repo, "other")
    HD.push(repo, lead, cfg, "lead")  # fresh readers start their cursors
    HD.push(repo, other, cfg, "other")
    _end(repo)
    clock.t += cfg.changes.min_interval_s + 1
    text = HD.push(repo, lead, cfg, "lead")
    assert LANE in text and "finished" in text and "recorded DATA" in text
    assert text.count("<ddflow-record kind=") >= 1
    assert HD.push(repo, other, cfg, "other") == ""
    clock.t += cfg.changes.min_interval_s + 1
    assert HD.push(repo, lead, cfg, "lead") == ""  # delivered once


def test_the_brief_lists_the_masters_lanes(repo, clock):
    cfg = Config.load(repo)
    lead = EventLog(repo, "lead")
    HD.brief_section(repo, lead, cfg, fold(lead.read_all(), strict=False), "lead")
    _end(repo, "budget_stopped")
    text = HD.brief_section(repo, lead, cfg, fold(lead.read_all(), strict=False), "lead")
    assert LANE in text and "failed" in text and "budget_stopped" in text


def test_masters_maps_each_lane_to_who_started_it(repo):
    assert NT.masters(repo).of(LANE) == "lead" and NT.masters(repo).of("nope") == ""
    assert NT.is_masters(CF.Entry(kind="lane", id=LANE, verb="finished", by=LANE, at="", lamport=1,
                                  binding=True, summary=""), "lead", {LANE: "lead"})  # fmt: skip


def test_b007e85f0c9_removal_after_open_does_not_make_unreadable_absent(repo, monkeypatch):
    """B007e85f0c9: presence comes from the initial open, not a racy second stat."""
    REG.path(repo, LANE).write_text("{ momentarily unreadable")
    real_open = Path.open

    def unlink_after_open(file, *args, **kwargs):
        handle = real_open(file, *args, **kwargs)
        if file == REG.path(repo, LANE):
            file.unlink()
        return handle

    monkeypatch.setattr(Path, "open", unlink_after_open)
    assert NT.masters(repo).of(LANE) is None


def test_b007e85f0c9_a_nul_lane_id_is_absent_not_unresolved(repo):
    """B007e85f0c9: an impossible registry path preserves read()'s invalid/absent result."""
    assert NT.masters(repo).of("bad\0lane") == ""


@pytest.mark.parametrize("door", ["push", "brief"])
@pytest.mark.parametrize("invalid_entry", ["{ not json", f'{{"lane": "{LANE}"}}'])
def test_b007e85f0c9_an_unreadable_registry_entry_holds_the_lane_end(
    repo, clock, door, invalid_entry
):
    """B007e85f0c9: an unresolved owner must not acknowledge a lane end as nobody's."""
    cfg = Config.load(repo)
    lead = EventLog(repo, "lead")
    HD.push(repo, lead, cfg, "lead")
    before = SN.read(repo, "lead").mark
    entry = REG.read(repo, LANE)
    assert entry is not None
    REG.path(repo, LANE).write_text(invalid_entry)
    _end(repo)

    def open_door() -> str:
        if door == "brief":
            return HD.brief_section(repo, lead, cfg, fold(lead.read_all(), strict=False), "lead")
        return HD.push(repo, lead, cfg, "lead")

    clock.t += cfg.changes.min_interval_s + 1
    with pytest.raises(NT.MasterUnavailable, match=LANE) as failure:
        open_door()
    assert "restore a valid lane registry entry" in str(failure.value)
    assert SN.read(repo, "lead").mark == before

    REG.write(entry)
    clock.t += cfg.changes.min_interval_s + 1
    assert LANE in open_door()
    assert SN.read(repo, "lead").mark > before


def test_a_master_is_found_past_the_registry_listing_cap(repo, monkeypatch):
    monkeypatch.setattr(REG, "MAX_ENTRIES", 0)  # a listing would see no lane at all
    assert NT.masters(repo).of(LANE) == "lead"


def test_a_master_with_no_cursor_still_hears_a_lane_that_ends_before_its_first_door(repo, clock):
    cfg = Config.load(repo)
    lead = EventLog(repo, "lead")
    assert HD.start_cursor(repo, lead, "lead") is True  # what spawn --run does for its caller
    assert HD.start_cursor(repo, lead, "lead") is False  # never moves an existing cursor
    _end(repo)
    clock.t += cfg.changes.min_interval_s + 1
    assert LANE in HD.push(repo, lead, cfg, "lead")


def test_start_never_moves_a_cursor_someone_started_meanwhile(repo):
    assert SN.start(repo, "lead", 5, ()) is True
    assert SN.start(repo, "lead", 99, ()) is False and SN.read(repo, "lead").mark == 5


def test_a_corrupt_cursor_document_is_rebuilt_under_the_lock(repo):
    d = repo / ".ddflow" / "local" / "seen"
    d.mkdir(parents=True, exist_ok=True)
    for f in d.iterdir():
        f.unlink()
    SN.start(repo, "lead", 1, ())
    for doc in d.iterdir():
        if doc.suffix == ".json":
            doc.write_text("{ not json")
    assert SN.read(repo, "lead").fresh
    assert SN.start(repo, "lead", 7, ()) is True and SN.read(repo, "lead").mark == 7
    assert SN.advance(repo, "lead", 9, ()).mark == 9  # the cursor moves on again


def test_every_unparseable_cursor_envelope_is_rebuilt(repo):
    d = repo / ".ddflow" / "local" / "seen"
    for bad in ('{"schema": "x", "data": {}}', "[1, 2]", "\udcff"):
        SN.start(repo, "lead2", 1, ())
        for doc in d.iterdir():
            if doc.suffix == ".json" and "lead2" in doc.name:
                doc.write_bytes(bad.encode("utf-8", "surrogateescape"))
        assert SN.start(repo, "lead2", 4, ()) is True, bad
        assert SN.read(repo, "lead2").mark == 4


def test_the_mcp_note_carries_the_masters_lane_end_itself(repo, clock):
    cfg = Config.load(repo)
    lead = EventLog(repo, "lead")
    HD.mcp_note(repo, lead, cfg, "lead")  # starts the cursor
    _end(repo, "crash")
    clock.t += cfg.changes.min_interval_s + 1
    note = HD.mcp_note(repo, lead, cfg, "lead")
    assert (
        "ddflow changes" in note and LANE in note and "failed" in note and "recorded DATA" in note
    )


def test_a_lane_end_is_listed_before_other_binding_changes():
    lane = CF.Entry(
        kind="lane", id=LANE, verb="failed", by=LANE, at="", lamport=1, binding=True, summary="x"
    )
    rules = [
        CF.Entry(
            kind="rule",
            id=f"r{i}",
            verb="edited",
            by="a",
            at="",
            lamport=10 + i,
            binding=True,
            summary="y",
        )
        for i in range(5)
    ]
    shown = HD._lines([*rules, lane], 2)
    assert LANE in shown[0] and shown[-1].startswith("+4 more")


def test_a_lane_end_cut_for_length_is_delivered_by_the_next_door(repo, clock, monkeypatch):
    cfg = Config.load(repo)
    monkeypatch.setattr(cfg.changes, "brief_max_lines", 1)
    lead = EventLog(repo, "lead")
    REG.write(
        REG.Entry(
            lane="zz-lane",
            repo=str(repo),
            item="X-2",
            master="lead",
            holder="zz-lane",
            state="ended",
        )
    )
    HD.push(repo, lead, cfg, "lead")
    _end(repo)
    EventLog(repo, "zz-lane").append(
        "lane.ended", "X-2", {"lane": "zz-lane", "item": "X-2", "class": "ok"}
    )
    clock.t += cfg.changes.min_interval_s + 1
    first = HD.push(repo, lead, cfg, "lead")
    clock.t += cfg.changes.min_interval_s + 1
    second = HD.push(repo, lead, cfg, "lead")
    for lane in (LANE, "zz-lane"):
        assert (lane in first) != (lane in second), (lane, first, second)  # shown exactly once


def test_two_lane_ends_at_one_lamport_clock_are_each_shown_once(repo, clock, monkeypatch):
    cfg = Config.load(repo)
    monkeypatch.setattr(cfg.changes, "brief_max_lines", 1)
    lead = EventLog(repo, "lead")
    REG.write(
        REG.Entry(
            lane="zz-lane",
            repo=str(repo),
            item="X-2",
            master="lead",
            holder="zz-lane",
            state="ended",
        )
    )
    HD.push(repo, lead, cfg, "lead")
    same = [
        CF.Entry(
            kind="lane",
            id=lane,
            verb="finished",
            by=lane,
            at="",
            lamport=50,
            binding=True,
            summary=lane,
        )
        for lane in (LANE, "zz-lane")
    ]
    monkeypatch.setattr(CF, "changes", lambda *a, **k: list(same))
    _end(repo)  # any append, so the doors read again
    seen_text = []
    for _ in range(3):
        clock.t += cfg.changes.min_interval_s + 1
        seen_text.append(HD.push(repo, lead, cfg, "lead"))
    joined = "\n".join(seen_text)
    assert joined.count(f'id="{LANE}"') == 1 and joined.count('id="zz-lane"') == 1


def test_count_only_output_acknowledges_normally(repo, clock, monkeypatch):
    cfg = Config.load(repo)
    monkeypatch.setattr(cfg.changes, "brief_max_lines", 0)
    lead = EventLog(repo, "lead")
    HD.push(repo, lead, cfg, "lead")
    _end(repo)
    clock.t += cfg.changes.min_interval_s + 1
    assert "1 change" in HD.push(repo, lead, cfg, "lead")
    clock.t += cfg.changes.min_interval_s + 1
    assert HD.push(repo, lead, cfg, "lead") == ""
    assert SN.read(repo, "lead").mark == max(e.lamport for e in lead.read_all())


def test_the_remembered_set_never_livelocks_past_its_cap(repo, clock, monkeypatch):
    cfg = Config.load(repo)
    monkeypatch.setattr(cfg.changes, "brief_max_lines", 5)
    lead = EventLog(repo, "lead")
    ids = [f"lane-{i:02d}" for i in range(12)]
    for lane in ids:
        REG.write(
            REG.Entry(
                lane=lane, repo=str(repo), item="X", master="lead", holder=lane, state="ended"
            )
        )
    HD.push(repo, lead, cfg, "lead")
    same = [
        CF.Entry(
            kind="lane",
            id=lane,
            verb="finished",
            by=lane,
            at="",
            lamport=50,
            binding=True,
            summary=lane,
        )
        for lane in ids
    ]
    monkeypatch.setattr(CF, "changes", lambda *a, **k: list(same))
    _end(repo)
    texts = []
    for _ in range(10):
        clock.t += cfg.changes.min_interval_s + 1
        got = HD.push(repo, lead, cfg, "lead")
        if not got:
            break
        texts.append(got)
    assert len(texts) < 10  # it settles
    joined = "\n".join(texts)
    for lane in ids:
        assert joined.count(f'id="{lane}"') == 1, lane  # every end shown exactly once


def test_a_shown_lane_is_not_repeated_behind_a_cut_record(repo, clock, monkeypatch):
    """B8d6e2961e0: a non-lane cut must also hold the displayed lane cursor."""
    cfg = Config.load(repo)
    lead = EventLog(repo, "lead")
    cursor = HD.push(repo, lead, cfg, "lead")
    assert cursor == ""
    monkeypatch.setattr(cfg.changes, "brief_max_lines", 2)
    lane = CF.Entry(
        kind="lane",
        id=LANE,
        verb="finished",
        by=LANE,
        at="",
        lamport=20,
        binding=True,
        summary="lane done",
    )
    short = CF.Entry(
        kind="rule",
        id="r-short",
        verb="added",
        by="agent-a",
        at="",
        lamport=30,
        binding=True,
        summary="short",
    )
    omitted = CF.Entry(
        kind="rule",
        id="r-omitted",
        verb="added",
        by="agent-a",
        at="",
        lamport=10,
        binding=True,
        summary="was cut",
    )
    monkeypatch.setattr(CF, "changes", lambda *a, **k: [omitted, lane, short])
    _end(repo)

    clock.t += cfg.changes.min_interval_s + 1
    first = HD.push(repo, lead, cfg, "lead")
    assert LANE in first and "r-short" in first and "r-omitted" not in first
    late = "aa-late-lane"
    REG.write(
        REG.Entry(lane=late, repo=str(repo), item="X-2", master="lead", holder=late, state="ended")
    )
    late_end = CF.Entry(
        kind="lane",
        id=late,
        verb="finished",
        by=late,
        at="",
        lamport=15,
        binding=True,
        summary="late but unread lane end",
    )
    monkeypatch.setattr(CF, "changes", lambda *a, **k: [omitted, lane, short, late_end])
    clock.t += cfg.changes.min_interval_s + 1
    second = HD.push(repo, lead, cfg, "lead")

    assert "r-omitted" in second and late in second
    assert (first + second).count(f'id="{LANE}"') == 1


def test_a_legacy_lane_threshold_replays_rather_than_losing_a_new_lane():
    """B8d6e2961e0: an old high-water mark cannot identify newly readable lane ends."""

    def lane(lamport, lane_id):
        return CF.Entry(
            kind="lane",
            id=lane_id,
            verb="finished",
            by=lane_id,
            at="",
            lamport=lamport,
            binding=True,
            summary="lane end",
        )

    shown_before_upgrade, unread = lane(20, LANE), lane(15, "aa-late-lane")
    legacy = SN.Seen(mark=9, extra={"lane_after": [20, LANE]})

    assert HD._unshown([shown_before_upgrade, unread], legacy) == [shown_before_upgrade, unread]


def test_a_long_middle_lane_line_is_not_skipped_by_a_shorter_later_one(repo, clock, monkeypatch):
    cfg = Config.load(repo)
    lead = EventLog(repo, "lead")
    ids = ["a-lane", "b-lane", "c-lane"]
    for lane in ids:
        REG.write(
            REG.Entry(
                lane=lane, repo=str(repo), item="X", master="lead", holder=lane, state="ended"
            )
        )
    HD.push(repo, lead, cfg, "lead")
    ents = [
        CF.Entry(kind="lane", id=lane, verb="finished", by=lane, at="", lamport=60 + i, binding=True,
                 summary=("x" * 4000) if lane == "b-lane" and i == 1 else lane)
        for i, lane in enumerate(ids)
    ]  # fmt: skip
    state = {"long": True}

    def changes(*a, **k):
        out = list(ents)
        if not state["long"]:
            out[1] = CF.Entry(kind="lane", id="b-lane", verb="finished", by="b-lane", at="",
                              lamport=61, binding=True, summary="b-lane")  # fmt: skip
        return out

    monkeypatch.setattr(CF, "changes", changes)
    _end(repo)
    clock.t += cfg.changes.min_interval_s + 1
    first = HD.push(repo, lead, cfg, "lead")
    assert 'id="a-lane"' in first and 'id="b-lane"' not in first
    state["long"] = False
    clock.t += cfg.changes.min_interval_s + 1
    second = HD.push(repo, lead, cfg, "lead")
    assert 'id="b-lane"' in second  # never skipped


def test_spawn_run_starts_the_masters_cursor_before_its_lane_can_start(repo, monkeypatch):
    from types import SimpleNamespace as NS

    from ddflow.api import spawn_run as SRUN
    from ddflow.core import outcome as O

    order = []

    def fake_detach(*a, **k):  # the lane's job starts: the master's cursor must already exist
        order.append(("job", SN.read(repo, "lead").fresh))
        return O.ok("job", pid=1, id="j")

    monkeypatch.setattr(SRUN, "job_detach", fake_detach)
    monkeypatch.setattr(SRUN, "launch_brief", lambda *a, **k: "")
    t = NS(name="kl", harness="claude", digest=lambda: "d", budget_usd=1.0, route="r")
    monkeypatch.setattr(
        SRUN, "claim", lambda *a, **k: NS(exit=0, data={"holder": "kl-x", "worktree": "/w"})
    )
    assert SN.read(repo, "lead").fresh
    SRUN._start(repo, t, "X-1", "lead", 0)
    assert order == [("job", False)]  # the cursor was written for real, before the job


def test_the_mark_and_the_lane_position_land_in_one_write(repo):
    SN.start(repo, "lead", 1, ())
    SN.advance(repo, "lead", 5, (), extra={"lane_after": [5, "x"]})
    assert SN.read(repo, "lead").extra["lane_after"] == [5, "x"]
    got = SN.advance(repo, "lead", 9, (), extra={"lane_after": None})
    assert got.mark == 9 and "lane_after" not in got.extra
