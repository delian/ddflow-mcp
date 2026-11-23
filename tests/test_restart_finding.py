"""RS-restart-finding: ONE RESTARTED finding when the boot id changes, instead of ten separate
IDLE / ORPHAN_WAIT / CRASHED alarms; the previous and current boot id are kept."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ddflow.core import health as H
from ddflow.infra import worktree as W
from ddflow.infra.worktree import _boot as B

T = 1_800_000_000.0
BOOT = T - 600  # the machine booted 10 minutes before "now"


def _limits() -> H.Limits:
    return H.Limits(stall_s=3600, runaway_s=14400, idle_s=900, reply_s=0, crash_s=0, orphan_s=0)


def _lane(
    item: str, holder: str, renewed: float, progress: float, live: bool = True, expires: float = 0.0
) -> H.Lane:
    return H.Lane(
        item=item, holder=holder, live=live, progress_at=progress, work=False, renewed_at=renewed,
        expires_at=expires,
    )  # fmt: skip


def _restart(**kw) -> H.Restart:
    base = {"previous": "boot-a", "boot_id": "boot-b", "detected_at": T - 300, "boot_time": BOOT}
    base.update(kw)
    return H.Restart(**base)


def _found(lanes, restart, runs=()):
    return H.inspect(list(lanes), [], [], [], T, _limits(), list(runs), restart=restart)


def _dead_and_alive():
    dead_a = _lane("A", "lane-a", renewed=BOOT - 60, progress=BOOT - 60)  # last beat before boot
    dead_b = _lane("B", "lane-b", renewed=BOOT - 120, progress=BOOT - 120)
    alive = _lane("C", "lane-c", renewed=T - 30, progress=T - 2000)  # beat after boot, but idle
    return dead_a, dead_b, alive


def test_one_restarted_finding_names_the_dead_lanes_once():
    found = _found(_dead_and_alive(), _restart())
    (f,) = [x for x in found if x.kind == H.RESTARTED]
    assert [row["holder"] for row in f.evidence["lanes"]] == ["lane-a", "lane-b"]
    assert "lane-a" in f.detail and "lane-b" in f.detail and "lane-c" not in f.detail
    assert f.fix == "ddflow handoff"


def test_the_finding_carries_owner_next_call_and_a_dedupe_key():
    (f,) = [x for x in _found(_dead_and_alive(), _restart()) if x.kind == H.RESTARTED]
    assert f.evidence["owner"] and f.evidence["next"] == "ddflow handoff"
    assert f.evidence["dedupe"] == "restarted:boot-b"
    assert (f.evidence["previous"], f.evidence["boot_id"]) == ("boot-a", "boot-b")
    assert f.key == (H.RESTARTED, "", "")  # one per machine: a later restart replaces it


def test_the_per_lane_idle_noise_of_the_dead_lanes_is_suppressed_others_are_not():
    dead = _lane("A", "lane-a", renewed=BOOT - 60, progress=BOOT - 1000)  # would be IDLE alone
    alive = _lane("C", "lane-c", renewed=T - 30, progress=T - 2000)  # idle after the boot
    without = H.inspect([dead, alive], [], [], [], T, _limits())
    assert {(f.kind, f.item) for f in without} >= {(H.IDLE, "A"), (H.IDLE, "C")}
    with_restart = _found([dead, alive], _restart())
    kinds = {(f.kind, f.item) for f in with_restart}
    assert (H.IDLE, "A") not in kinds  # explained by the restart
    assert (H.IDLE, "C") in kinds  # unrelated lane: unaffected
    assert (H.RESTARTED, "") in kinds


def test_orphan_wait_of_a_dead_lane_is_suppressed_too():
    dead = _lane("A", "lane-a", renewed=BOOT - 60, progress=BOOT - 60)
    run = H.Run(item="A", gate="ci", pid=1, started_at=BOOT - 100, alive=False, outcome="")
    limits = H.Limits(stall_s=0, runaway_s=0, idle_s=0, reply_s=0, crash_s=0, orphan_s=60)
    base = H.inspect([dead], [], [], [], T, limits, [run])
    assert any(f.kind == H.ORPHAN_WAIT for f in base)
    got = H.inspect([dead], [], [], [], T, limits, [run], restart=_restart())
    assert not any(f.kind == H.ORPHAN_WAIT for f in got)


def test_crashed_is_never_suppressed_recovery_still_needs_it():
    dead = H.Lane(
        item="A", holder="lane-a", live=False, progress_at=BOOT - 60, work=True,
        renewed_at=BOOT - 60,
    )  # fmt: skip
    got = _found([dead], _restart())
    assert any(f.kind == H.CRASHED for f in got) and any(f.kind == H.RESTARTED for f in got)


def test_after_the_window_the_noise_returns_but_the_finding_stays_while_a_dead_lane_holds_a_lease():
    old = _restart(detected_at=T - 7200, window_s=3600)
    dead = _lane("A", "lane-a", renewed=BOOT - 60, progress=BOOT - 1000)  # idle, died with the boot
    found = _found([dead], old)
    kinds = {(f.kind, f.item) for f in found}
    assert (H.IDLE, "A") in kinds  # the suppression is bounded: the alarm is back
    assert (H.RESTARTED, "") in kinds  # a dead lane still holds its lease: nobody resumed it


def test_after_the_window_with_no_dead_lane_left_there_is_no_finding():
    old = _restart(detected_at=T - 7200, window_s=3600)
    fresh = _lane("C", "lane-c", renewed=T - 30, progress=T - 20)  # beat after the boot
    assert not any(f.kind == H.RESTARTED for f in _found([fresh], old))


def test_a_window_of_zero_turns_the_finding_and_the_folding_off():
    dead = _lane("A", "lane-a", renewed=BOOT - 60, progress=BOOT - 1000)
    found = _found([dead], _restart(window_s=0))
    assert not any(f.kind == H.RESTARTED for f in found)
    assert any(f.kind == H.IDLE for f in found)


def test_no_restart_fact_changes_nothing():
    assert not any(f.kind == H.RESTARTED for f in _found(_dead_and_alive(), None))


def test_vanished_tmp_files_are_named_and_the_list_is_capped():
    r = _restart(vanished=tuple(f"/tmp/pad/brief-{i}.md" for i in range(30)), lanes_max=5)
    (f,) = [x for x in _found(_dead_and_alive(), r) if x.kind == H.RESTARTED]
    assert "brief-0.md" in f.detail and "brief-29.md" not in f.detail
    assert "25 more" in f.detail
    assert len(f.evidence["vanished"]) == 5


def test_the_lanes_listing_is_capped_with_a_count():
    lanes = [_lane(f"I{i}", f"lane-{i}", renewed=BOOT - 60, progress=BOOT - 60) for i in range(8)]
    (f,) = [x for x in _found(lanes, _restart(lanes_max=3)) if x.kind == H.RESTARTED]
    assert len(f.evidence["lanes"]) == 3 and f.evidence["lanes_total"] == 8
    assert "5 more" in f.detail


def test_restarted_is_first_in_the_kind_order_and_is_advice_only():
    assert H.KINDS[0] == H.RESTARTED
    from ddflow.config import Config
    from ddflow.services import healthwatch as HW

    cfg = Config()
    assert HW.modes(cfg, "apply")[H.RESTARTED] == "propose"  # a detector: never applies


class TestBootMarker:
    @pytest.fixture(autouse=True)
    def _adopted(self, tmp_path: Path):
        (tmp_path / ".ddflow").mkdir()  # an adopted repository: the boot record is written there

    def test_a_changed_boot_keeps_previous_and_current_and_the_time(
        self, tmp_path: Path, monkeypatch
    ):
        proc = tmp_path / "boot_id"
        monkeypatch.setattr(B, "BOOT_ID_PROC", str(proc))
        proc.write_text("boot-a\n")
        assert B.observe_boot(tmp_path, now=T - 5000)["changed"] is False  # baseline
        assert B.restart_record(tmp_path) == {}
        proc.write_text("boot-b\n")
        out = B.observe_boot(tmp_path, now=T)
        assert out["changed"] is True
        rec = B.restart_record(tmp_path)
        assert (rec["previous"], rec["boot_id"], rec["detected_at"]) == ("boot-a", "boot-b", T)
        # the marker is overwritten with the current id, yet the record keeps both
        assert B.stored_boot(tmp_path) == "boot-b"
        again = B.observe_boot(tmp_path, now=T + 10)
        assert again["changed"] is False
        assert B.restart_record(tmp_path)["previous"] == "boot-a"  # not lost by the second look

    def test_the_restart_is_kept_even_when_the_marker_write_fails(
        self, tmp_path: Path, monkeypatch
    ):
        proc = tmp_path / "boot_id"
        monkeypatch.setattr(B, "BOOT_ID_PROC", str(proc))
        proc.write_text("boot-a\n")
        B.observe_boot(tmp_path, now=T - 5000)
        proc.write_text("boot-b\n")
        monkeypatch.setattr(B, "_record", lambda m, cur: None)  # the marker is never overwritten
        B.observe_boot(tmp_path, now=T)
        assert B.restart_record(tmp_path)["previous"] == "boot-a"  # the pair was kept first

    def test_a_second_reboot_replaces_the_record(self, tmp_path: Path, monkeypatch):
        proc = tmp_path / "boot_id"
        monkeypatch.setattr(B, "BOOT_ID_PROC", str(proc))
        for boot, at in (("a", 1.0), ("b", 2.0), ("c", 3.0)):
            proc.write_text(boot + "\n")
            B.observe_boot(tmp_path, now=at)
        rec = B.restart_record(tmp_path)
        assert (rec["previous"], rec["boot_id"], rec["detected_at"]) == ("b", "c", 3.0)

    def test_a_corrupt_or_foreign_record_reads_as_none(self, tmp_path: Path):
        p = tmp_path / ".ddflow" / "local" / "restart.json"
        p.parent.mkdir(parents=True)
        for bad in ("{not json", "[1,2]", '{"boot_id": 7}', ""):
            p.write_text(bad, encoding="utf-8")
            assert B.restart_record(tmp_path) == {}, bad

    def test_an_unreadable_boot_id_records_nothing(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(B, "BOOT_ID_PROC", str(tmp_path / "missing"))
        assert B.observe_boot(tmp_path, now=T)["changed"] is False
        assert B.restart_record(tmp_path) == {}

    def test_an_unadopted_repository_gets_nothing_written(self, tmp_path: Path, monkeypatch):
        """No `.ddflow/` (never `ddflow init`ed): a health read must not create it."""
        (tmp_path / ".ddflow").rmdir()
        proc = tmp_path / "boot_id"
        monkeypatch.setattr(B, "BOOT_ID_PROC", str(proc))
        proc.write_text("boot-a\n")
        out = B.observe_boot(tmp_path, now=T)
        assert out == {"boot_id": "boot-a", "previous": "", "changed": False}
        assert not (tmp_path / ".ddflow").exists()

    def test_the_record_is_exported_from_the_worktree_layer(self):
        assert W.restart_record is B.restart_record


def test_the_fact_is_built_from_the_record_only_while_it_is_the_current_boot(tmp_path, monkeypatch):
    (tmp_path / ".ddflow").mkdir()  # an adopted repository
    from ddflow.config import Config
    from ddflow.services import recovery_boot as RB

    proc = tmp_path / "boot_id"
    monkeypatch.setattr(B, "BOOT_ID_PROC", str(proc))
    proc.write_text("boot-a\n")
    B.observe_boot(tmp_path, now=T - 9000)
    proc.write_text("boot-b\n")
    cfg = Config()
    fact = RB.fact(tmp_path, cfg, T, [])
    assert fact is not None and (fact.previous, fact.boot_id) == ("boot-a", "boot-b")
    assert fact.window_s == cfg.restart.window_s and fact.lanes_max == cfg.restart.lanes_max
    # a record that does not describe this boot (hand-edited / stale) is not a restart
    rec = tmp_path / ".ddflow" / "local" / "restart.json"
    data = json.loads(rec.read_text(encoding="utf-8"))
    data["boot_id"] = "boot-zzz"
    rec.write_text(json.dumps(data), encoding="utf-8")
    assert RB.fact(tmp_path, cfg, T, []) is None


def test_a_recorded_tmp_brief_that_is_gone_is_listed_as_vanished(tmp_path, monkeypatch):
    (tmp_path / ".ddflow").mkdir()  # an adopted repository
    from lanes_fixture import Log

    from ddflow.config import Config
    from ddflow.services import recovery_boot as RB

    # a recorded path is cut at 120 characters, and the project's temp folder (where pytest's
    # tmp_path is) is a long one: the directory a restart wipes is stood in for by a short one
    tmp = Path("/tmp")
    from ddflow.adapters import fsio

    monkeypatch.setattr(fsio, "system_temp_root", lambda: tmp)
    proc = tmp_path / "boot_id"
    monkeypatch.setattr(B, "BOOT_ID_PROC", str(proc))
    proc.write_text("boot-a\n")
    B.observe_boot(tmp_path, now=T - 9000)
    proc.write_text("boot-b\n")
    g = Log()
    gone = str(tmp / "ddflow-restart-test" / "brief-gone.md")
    g.add(
        "session.note", "s", "lead", T - 8000, text="[to lane-a] go", source="directive",
        launch=True, item="A", brief=gone,
    )  # fmt: skip
    fact = RB.fact(tmp_path, Config(), T, g.events, holders=["lane-a"])
    assert fact is not None and gone in fact.vanished


def test_the_cli_health_shows_one_restarted_finding(repo, monkeypatch):
    from conftest import run_cli

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "X", "--title", "X fixture", "--globs", "f.py")
    assert run_cli(repo, "claim", "X", "--no-worktree", agent="lane-a")[0] == 0
    # a restart AFTER the lease was last renewed: the lease predates the boot
    rec = repo / ".ddflow" / "local" / "restart.json"
    rec.parent.mkdir(parents=True, exist_ok=True)
    cur = B.boot_id()
    if not cur:
        import pytest

        pytest.skip("no /proc/sys/kernel/random/boot_id: the detector cannot run on this host")
    import time

    now = time.time()
    rec.write_text(
        json.dumps(
            {"previous": "old-boot", "boot_id": cur, "detected_at": now + 1, "boot_time": now + 1}
        ),
        encoding="utf-8",
    )
    (repo / ".ddflow" / "local" / "boot").write_text(cur + "\n", encoding="utf-8")
    code, out, err = run_cli(repo, "health", "--json")
    assert code in (0, 1), out + err
    body = json.loads(out)
    rows = [f for f in body.get("findings", []) if f["kind"] == "restarted"]
    assert len(rows) == 1 and rows[0]["evidence"]["lanes"][0]["holder"] == "lane-a"


def test_the_knobs_are_declared_with_defaults_and_fragments():
    from ddflow.config import Config

    cfg = Config()
    assert cfg.restart.window_s > 0 and cfg.restart.lanes_max > 0
    root = Path(__file__).resolve().parent.parent
    for k in ("window_s", "lanes_max"):
        assert (root / f"ddflow/templates/upgrade/unreleased/knob_added.restart.{k}.toml").is_file()


def test_a_record_without_the_previous_id_is_rejected_not_a_crash(tmp_path, monkeypatch):
    from ddflow.config import Config
    from ddflow.services import recovery_boot as RB

    proc = tmp_path / "boot_id"
    monkeypatch.setattr(B, "BOOT_ID_PROC", str(proc))
    proc.write_text("boot-b\n")
    rec = tmp_path / ".ddflow" / "local" / "restart.json"
    rec.parent.mkdir(parents=True)
    rec.write_text(json.dumps({"boot_id": "boot-b", "detected_at": 1, "boot_time": 1}))
    (tmp_path / ".ddflow" / "local" / "boot").write_text("boot-b\n")
    assert RB.fact(tmp_path, Config(), T, []) is None


def test_the_same_vanished_path_is_listed_once(tmp_path, monkeypatch):
    from lanes_fixture import Log

    from ddflow.adapters import fsio
    from ddflow.config import Config
    from ddflow.services import recovery_boot as RB

    tmp = Path("/tmp")  # see the test above: a short stand-in for the directory a restart wipes
    monkeypatch.setattr(fsio, "system_temp_root", lambda: tmp)
    shared = str(tmp / "ddflow-restart-dup" / "rules.md")
    g = Log()
    for lane in ("lane-a", "lane-b"):
        g.add(
            "session.note", "s", "lead", T - 8000, text=f"[to {lane}] go", source="directive",
            launch=True, item="A", brief=shared,
        )  # fmt: skip
    got = RB._vanished(Config(), g.events, ["lane-a", "lane-b"])
    assert got.count(shared) == 1


def test_a_lease_that_had_lapsed_before_the_boot_did_not_die_with_the_restart():
    early = _lane(
        "X", "lane-x", renewed=BOOT - 200_000, progress=BOOT - 200_000, expires=BOOT - 100_000
    )
    during = _lane("A", "lane-a", renewed=BOOT - 60, progress=BOOT - 60, expires=BOOT + 5000)
    found = _found([early, during], _restart())
    (f,) = [x for x in found if x.kind == H.RESTARTED]
    assert [row["holder"] for row in f.evidence["lanes"]] == ["lane-a"]
    # after the window only the lane that was running at the boot keeps the finding alive
    late = _found([early], _restart(detected_at=T - 7200, window_s=3600))
    assert not any(x.kind == H.RESTARTED for x in late)


def test_a_holder_that_stopped_renewing_long_before_the_boot_did_not_die_with_it():
    """A long lease (7 days) whose holder went quiet two days before the boot is still 'valid at the
    boot', but it did not die with the restart: only a recent renewal counts."""
    quiet = _lane(
        "X", "lane-x", renewed=BOOT - 172_800, progress=BOOT - 172_800, expires=BOOT + 432_000
    )
    recent = _lane("A", "lane-a", renewed=BOOT - 60, progress=BOOT - 60, expires=BOOT + 5000)
    (f,) = [x for x in _found([quiet, recent], _restart()) if x.kind == H.RESTARTED]
    assert [row["holder"] for row in f.evidence["lanes"]] == ["lane-a"]
    later = _found([quiet], _restart(detected_at=T - 7200, window_s=3600))
    assert not any(x.kind == H.RESTARTED for x in later)


def test_without_a_known_boot_time_the_renewal_window_is_not_applied():
    """When only the detection time is known it can be long after the boot: do not drop a lane that
    was running at the boot for a gap that the late detection created."""
    lane = _lane("A", "lane-a", renewed=T - 5000, progress=T - 5000, expires=T + 5000)
    rec = _restart(boot_time=0.0, detected_at=T - 300)
    (f,) = [x for x in _found([lane], rec) if x.kind == H.RESTARTED]
    assert [row["holder"] for row in f.evidence["lanes"]] == ["lane-a"]
