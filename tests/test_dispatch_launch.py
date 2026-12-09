"""Dispatch mode launch: the gate, the kill switch, the backend registry and approved templates."""

from __future__ import annotations

import os
from itertools import chain, repeat

import pytest
from conftest import run_cli, write_config

from ddflow.api import dispatch as dispatch_api
from ddflow.api import dispatch_launch as DLA
from ddflow.config import Config
from ddflow.config._errors import InvalidValue
from ddflow.core import outcome as O
from ddflow.infra.log import EventLog
from ddflow.services.approval import Verdict
from ddflow.services.dispatch import launch as DL
from ddflow.services.lanes import backend as BE
from ddflow.services.lanes.launch_template import Template


class FakeBackend(BE.BackendBase):
    name = "fakeback"

    def __init__(self):
        self.started: list[tuple[str, str]] = []
        self.refuse = False

    def start(self, repo, *, template, item, agent=""):
        if self.refuse:
            return O.refused("fake", "the fake start gate is shut")
        self.started.append((template, item))
        return O.ok("fake", lane={"id": f"lane-{item}"})


ROWS = [{"item": f"T{n}", "agent": "tpl", "lane": "tpl", "note": "", "globs": []} for n in range(5)]


@pytest.fixture
def fake(monkeypatch):
    be = FakeBackend()
    BE.BACKENDS.register(be, "fakeback")
    monkeypatch.setattr(
        dispatch_api, "dispatch", lambda *a, **k: O.ok("dispatch", starts=list(ROWS), text="")
    )
    tpl = Template(name="tpl", harness="fixture", route="local", family="fixture")
    monkeypatch.setattr(DLA.T, "load", lambda *_a, **_k: ({"tpl": tpl}, {}))
    monkeypatch.setattr(DLA.T, "approved", lambda _st, _t: Verdict(True, ""))
    yield be
    BE.BACKENDS.unregister("fakeback")


def _arm(repo, *pairs):
    base = [("dispatch.mode", "launch"), ("dispatch.backend", "fakeback")]
    err, _ = write_config(repo, [*base, *pairs], local=True)
    assert not err


def _notes(repo):
    return [e for e in EventLog(repo, "x").read_all() if e.data.get("source") == "dispatch.launch"]


def test_gate_pure():
    ok = DL.Gate("launch", True, False, 3)
    assert DL.refusals(ok) == ()
    codes = {r.code for r in DL.refusals(DL.Gate("propose", False, True, 0))}
    assert codes == {"mode-propose", "disabled", "kill-file", "launch-max"}
    assert len(DL.pick(ROWS, 2).take) == 2 and len(DL.pick(ROWS, 2).held) == 3


def test_default_mode_is_propose_and_starts_nothing(repo, fake):
    run_cli(repo, "init")
    got = DLA.launch(repo, backend="fakeback")
    assert got.exit == O.REFUSED and fake.started == []
    assert "mode-propose" in {r["code"] for r in got.data["refused"]}


def test_project_file_cannot_enable_launch(repo, fake):
    run_cli(repo, "init")
    err, _ = write_config(repo, [("dispatch.mode", "launch")])  # the committed layer
    assert err
    cfg = repo / ".ddflow" / "config.toml"  # a hand edit or a cloned project gets the same answer
    cfg.write_text(cfg.read_text() + '\n[dispatch]\nmode = "launch"\n')
    with pytest.raises(InvalidValue, match="operator-only"):
        Config.load(repo)  # loud: a committed `mode = "launch"` is never honoured
    assert fake.started == []


def test_launch_starts_planned_lanes_through_the_named_backend(repo, fake):
    run_cli(repo, "init")
    _arm(repo)
    got = DLA.launch(repo, backend="fakeback")
    assert got.exit == O.OK, got.reason
    assert fake.started == [("tpl", "T0"), ("tpl", "T1"), ("tpl", "T2")]  # launch_max 3
    assert [h["item"] for h in got.data["held"]] == ["T3", "T4"]
    assert len(_notes(repo)) == 1  # one audit note per tick


def test_kill_switch_file_stops_the_tick(repo, fake):
    run_cli(repo, "init")
    _arm(repo)
    off = DLA.switch(repo, "off")
    assert off.exit == O.OK and off.data["launching"] is False
    got = DLA.launch(repo, backend="fakeback")
    assert got.exit == O.REFUSED and fake.started == []
    assert "kill-file" in {r["code"] for r in got.data["refused"]}
    assert DLA.switch(repo, "on").data["launching"] is True
    assert DLA.launch(repo, backend="fakeback").exit == O.OK


def test_enabled_knob_is_a_kill_switch(repo, fake):
    run_cli(repo, "init")
    _arm(repo, ("dispatch.enabled", "false"))
    assert DLA.launch(repo, backend="fakeback").exit == O.REFUSED
    assert fake.started == []


def test_unapproved_template_never_starts(repo, fake, monkeypatch):
    run_cli(repo, "init")
    _arm(repo)
    monkeypatch.setattr(DLA.T, "approved", lambda _st, _t: Verdict(False, "digest changed"))
    got = DLA.launch(repo, backend="fakeback")
    assert fake.started == [] and len(got.data["skipped"]) == 5  # none spent a launch_max slot
    assert "not approved" in got.data["skipped"][0]["why"]


def test_backend_gate_refusal_skips_each_row_and_never_starts_one(repo, fake):
    run_cli(repo, "init")
    _arm(repo)
    fake.refuse = True
    got = DLA.launch(repo, backend="fakeback")
    assert got.data["started"] == [] and len(got.data["skipped"]) == 3
    assert "start gate" in got.data["skipped"][1]["why"]


def test_kill_file_created_mid_tick_stops_the_next_row(repo, fake):
    run_cli(repo, "init")
    _arm(repo)
    first = fake.start

    def start_then_kill(repo_, *, template, item, agent=""):
        out = first(repo_, template=template, item=item, agent=agent)
        DLA.switch(repo_, "off")
        return out

    fake.start = start_then_kill
    got = DLA.launch(repo, backend="fakeback")
    assert [s["item"] for s in got.data["started"]] == ["T0"]
    assert "kill file" in got.data["skipped"][0]["why"]


def test_unknown_backend_is_unavailable(repo, fake):
    run_cli(repo, "init")
    _arm(repo)
    got = DLA.launch(repo, backend="nonesuch")
    assert got.exit == O.NOTHING and got.data.get("unavailable")


def test_cli_switch_and_launch_surface(repo, fake):
    run_cli(repo, "init")
    code, out, _err = run_cli(repo, "dispatch", "status")
    assert code == 0 and "dispatch launching is off" in out
    code, out, err = run_cli(repo, "dispatch", "--launch")
    assert code == O.REFUSED and "dispatch only proposes" in out + err


def test_switch_never_touches_a_file_that_is_not_a_kill_file(repo, fake):
    run_cli(repo, "init")
    (repo / "keep.txt").write_text("tracked\n")
    err, _ = write_config(repo, [("dispatch.kill_file", "keep.txt")])
    assert not err
    for state in ("on", "off"):
        assert DLA.switch(repo, state).exit == O.REFUSED
    assert (repo / "keep.txt").read_text() == "tracked\n"


def test_enabled_knob_turned_off_mid_tick_stops_the_next_row(repo, fake):
    run_cli(repo, "init")
    _arm(repo)
    first = fake.start

    def start_then_disable(repo_, *, template, item, agent=""):
        out = first(repo_, template=template, item=item, agent=agent)
        err, _ = write_config(repo_, [("dispatch.enabled", "false")])
        assert not err
        return out

    fake.start = start_then_disable
    got = DLA.launch(repo, backend="fakeback")
    assert [s["item"] for s in got.data["started"]] == ["T0"]
    assert "switched off" in got.data["skipped"][0]["why"]


def test_switch_survives_a_binary_or_empty_file_named_as_kill_file(repo, fake):
    run_cli(repo, "init")
    (repo / "logo.bin").write_bytes(b"\xff\xfe\x00binary")
    (repo / ".gitkeep").write_text("")
    for name in ("logo.bin", ".gitkeep"):
        err, _ = write_config(repo, [("dispatch.kill_file", name)])
        assert not err
        for state in ("on", "off"):
            assert DLA.switch(repo, state).exit == O.REFUSED
    assert (repo / ".gitkeep").exists() and (repo / "logo.bin").exists()


def test_two_ticks_never_plan_at_once(repo, fake):
    run_cli(repo, "init")
    _arm(repo)
    write_config(repo, [("dispatch.launch_lock_wait_s", "0")])
    with DLA.fsio.file_lock(repo / DLA.LOCK):
        got = DLA.launch(repo, backend="fakeback")
    assert got.exit == O.REFUSED and fake.started == []
    assert DLA.launch(repo, backend="fakeback").exit == O.OK


def test_kill_file_refusal_names_the_real_command():
    (ref,) = [r for r in DL.refusals(DL.Gate("launch", True, True, 3)) if r.code == "kill-file"]
    assert ref.next.startswith("ddflow dispatch on") and "remove it by hand" in ref.next


def test_unusable_template_does_not_spend_a_launch_max_slot(repo, fake, monkeypatch):
    run_cli(repo, "init")
    _arm(repo, ("dispatch.launch_max", "1"))
    rows = [
        {"item": "A", "agent": "ghost", "lane": "ghost", "note": "", "globs": []},
        {"item": "B", "agent": "tpl", "lane": "tpl", "note": "", "globs": []},
    ]
    monkeypatch.setattr(
        dispatch_api, "dispatch", lambda *a, **k: O.ok("dispatch", starts=rows, text="")
    )
    got = DLA.launch(repo, backend="fakeback")
    assert fake.started == [("tpl", "B")]
    assert [s["item"] for s in got.data["skipped"]] == ["A"]


def test_a_file_that_only_quotes_the_marker_is_not_a_kill_file(repo, fake):
    run_cli(repo, "init")
    (repo / "notes.txt").write_text(f"see: {DLA.MARKER}\n")
    err, _ = write_config(repo, [("dispatch.kill_file", "notes.txt")])
    assert not err
    got = DLA.switch(repo, "on")
    assert got.exit == O.REFUSED and "not a kill file" in got.reason
    (repo / "notes.txt").write_text(DLA.KILL_TEXT + "operator notes\n")  # same prefix, more text
    assert DLA.switch(repo, "on").exit == O.REFUSED
    assert (repo / "notes.txt").exists()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs on this platform")
def test_switch_refuses_a_symlink_and_a_fifo_and_the_path_must_stay_inside(repo, fake):
    run_cli(repo, "init")
    (repo / "target.txt").write_text("keep\n")
    (repo / "link").symlink_to(repo / "target.txt")
    os.mkfifo(repo / "pipe")
    for name in ("link", "pipe"):
        err, _ = write_config(repo, [("dispatch.kill_file", name)])
        assert not err
        for state in ("on", "off"):
            assert DLA.switch(repo, state).exit == O.REFUSED  # a FIFO must not hang the switch
    assert (repo / "target.txt").read_text() == "keep\n"
    for bad in ("../x", "C:\\tmp\\x", "\\\\server\\share", "/abs"):
        err, _ = write_config(repo, [("dispatch.kill_file", bad)])
        assert err, bad


def test_a_lock_timeout_inside_the_tick_is_not_reported_as_the_launch_lock(repo, fake, monkeypatch):
    run_cli(repo, "init")
    _arm(repo)

    def boom(*_a, **_k):
        raise DLA.fsio.LockTimeout("ledger lock", 1.0)

    monkeypatch.setattr(dispatch_api, "dispatch", boom)
    with pytest.raises(DLA.fsio.LockTimeout):
        DLA.launch(repo, backend="fakeback")


def test_template_edited_after_the_first_check_does_not_start(repo, fake, monkeypatch):
    run_cli(repo, "init")
    _arm(repo, ("dispatch.launch_max", "1"))
    answers = iter([Verdict(True, "")] * len(ROWS))  # the filter passes every row ...
    answers = chain(answers, repeat(Verdict(False, "digest changed")))  # ... then it was edited
    monkeypatch.setattr(DLA.T, "approved", lambda _st, _t: next(answers))
    got = DLA.launch(repo, backend="fakeback")
    assert fake.started == []
    assert "not approved" in got.data["skipped"][0]["why"]


@pytest.mark.skipif(os.name == "nt", reason="needs symlink privileges")
def test_switch_refuses_a_symlinked_parent_that_leaves_the_project(repo, fake, tmp_path):
    run_cli(repo, "init")
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / "state").symlink_to(outside)
    err, _ = write_config(repo, [("dispatch.kill_file", "state/dispatch.off")])
    assert not err
    assert DLA.switch(repo, "off").exit == O.REFUSED
    assert not (outside / "dispatch.off").exists()


def test_kill_file_round_trips_byte_for_byte(repo, fake):
    run_cli(repo, "init")
    assert DLA.switch(repo, "off").exit == O.OK
    kill = repo / Config.load(repo).dispatch.kill_file
    assert kill.read_bytes() == DLA.KILL_TEXT.encode()  # no newline translation
    assert DLA.switch(repo, "on").exit == O.OK and not kill.exists()


@pytest.mark.skipif(os.name == "nt", reason="needs symlink privileges")
def test_switch_refuses_a_symlink_loop_in_the_parent(repo, fake):
    run_cli(repo, "init")
    (repo / "loop").symlink_to("loop")
    err, _ = write_config(repo, [("dispatch.kill_file", "loop/dispatch.off")])
    assert not err
    assert DLA.switch(repo, "off").exit == O.REFUSED


def test_route_is_the_single_entry_of_the_command(repo, fake):
    run_cli(repo, "init")
    assert DLA.route(repo, state="status").exit == O.OK
    assert DLA.route(repo, launch_it=True, backend="fakeback").exit == O.REFUSED  # propose mode
    assert "starts" in DLA.route(repo).data
