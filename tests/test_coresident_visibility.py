"""HYB-co-visibility: user-run sessions of known harnesses show as read-only external rows.

Two fake processes of one harness (kilo): one user-run, one ddflow lane (a registered pid). The
process table is a fake ``/proc`` directory read by ``adapters/procscan`` and handed to the pure
service as data."""

from __future__ import annotations

import threading
from pathlib import Path

from ddflow.adapters import procscan as PS
from ddflow.adapters.fakes.procscan import FakeProcTable
from ddflow.services.lanes import external as X

NAMES = {"kilo": ("kilo",), "claude": ("claude",)}
ME = 1000


def fake(proc: Path, pid: int, ppid: int, comm: str, argv: list[str], cwd: str, uid: int = ME):
    d = proc / str(pid)
    d.mkdir(parents=True)
    (d / "stat").write_text(f"{pid} ({comm}) S {ppid} 0 0\n")
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (d / "status").write_text(f"Name:\t{comm}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
    (d / "cwd").symlink_to(cwd)


def world(tmp_path: Path) -> Path:
    proc = tmp_path / "proc"
    fake(proc, 100, 1, "kilo", ["/usr/bin/kilo"], "/home/u/proj")  # the user's own agent
    fake(proc, 200, 1, "node", ["node", "/opt/kilo", "run"], "/work/lane")  # a ddflow lane
    fake(proc, 201, 200, "kilo", ["kilo", "child"], "/work/lane")  # its child
    fake(proc, 300, 1, "claude", ["claude"], "/home/u/proj2", uid=ME + 1)  # another user
    fake(proc, 400, 1, "tail", ["tail", "-f", "kilo"], "/")  # not an agent
    fake(proc, 500, 1, "python", ["python", "-m", "ddflow", "kilo"], "/")  # ddflow itself
    return proc


def scan(proc: Path, **kw):
    kw.setdefault("own_pid", 1)
    kw.setdefault("own_uid", ME)
    return X.scan(NAMES, PS.snapshot(proc, uid=ME), **kw)


def test_user_run_session_listed_lane_and_others_not(tmp_path: Path) -> None:
    rows = scan(world(tmp_path), skip_pids=[200])
    assert [(r.harness, r.pid, r.cwd) for r in rows] == [("kilo", 100, "/home/u/proj")]


def test_without_the_lane_pid_its_runner_would_show(tmp_path: Path) -> None:
    assert sorted(r.pid for r in scan(world(tmp_path))) == [100, 200]  # the lane registry excludes


def test_runner_patterns_are_configurable(tmp_path: Path) -> None:
    proc = tmp_path / "p"
    fake(proc, 10, 1, "ruby", ["ruby", "/opt/kilo"], "/a")
    assert scan(proc) == []
    assert [r.pid for r in scan(proc, runners=("ruby",))] == [10]
    fake(proc, 11, 1, "python3.12", ["python3.12", "/opt/kilo"], "/b")
    assert [r.pid for r in scan(proc)] == [11]  # the default python* pattern


def test_child_of_the_same_harness_is_the_same_session(tmp_path: Path) -> None:
    proc = tmp_path / "p"
    fake(proc, 10, 1, "kilo", ["kilo"], "/a")
    fake(proc, 11, 10, "kilo", ["kilo", "worker"], "/a")
    assert [r.pid for r in scan(proc)] == [10]


def test_item_attached_deepest_tree_wins_whatever_the_order(tmp_path: Path) -> None:
    rows = scan(world(tmp_path), skip_pids=[200])
    shallow, deep = ("T0", "/home", "other"), ("T1", "/home/u/proj", "user-kilo")
    for leases in ([shallow, deep], [deep, shallow]):
        got = X.attach_items(rows, leases)
        assert (got[0].item, got[0].holder) == ("T1", "user-kilo")
    assert "item T1" in X.render(got) and "read-only" in X.render(got)
    assert X.attach_items(rows, [])[0].item == ""


def test_no_proc_is_an_empty_snapshot_and_unavailable(tmp_path: Path) -> None:
    assert PS.snapshot(tmp_path / "missing") == []
    assert not PS.available(tmp_path / "missing")
    assert X.render([]) == ""


def _opened_by_a_snapshot(proc: Path, monkeypatch) -> list[str]:
    """What this thread read while it took a snapshot of ``proc``. The replaced methods serve the
    whole process, and a thread that an earlier test left may be reading the real /proc."""
    opened: list[str] = []
    mine = threading.get_ident()

    def noted(real):
        def read(self: Path, *a, **k):
            if threading.get_ident() == mine:
                opened.append(str(self))
            return real(self, *a, **k)

        return read

    for name in ("read_bytes", "read_text", "readlink"):
        monkeypatch.setattr(Path, name, noted(getattr(Path, name)))
    snap = PS.snapshot(proc, uid=ME)
    assert [p.pid for p in snap][:2] == [100, 200]  # the reads really returned data
    return opened


def test_snapshot_reads_only_the_process_table(tmp_path: Path, monkeypatch) -> None:
    proc = world(tmp_path)
    opened = _opened_by_a_snapshot(proc, monkeypatch)
    assert {p.rsplit("/", 1)[-1] for p in opened} == {"stat", "cmdline", "status", "cwd"}
    assert all(p.startswith(str(proc)) for p in opened)  # nothing outside the table


def test_what_another_thread_reads_meanwhile_is_not_the_snapshots(tmp_path: Path, monkeypatch):
    proc, real = world(tmp_path), PS.snapshot
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text("x")

    def beside(*a, **k):
        other = threading.Thread(target=elsewhere.read_text)
        other.start()
        other.join()
        return real(*a, **k)

    monkeypatch.setattr(PS, "snapshot", beside)
    assert str(elsewhere) not in _opened_by_a_snapshot(proc, monkeypatch)


def test_limit_caps_the_rows(tmp_path: Path) -> None:
    proc = tmp_path / "p"
    for i in range(5):
        fake(proc, 10 + i, 1, "kilo", ["kilo"], "/a")
    assert len(scan(proc, limit=2)) == 2


def test_session_sharing_an_ancestor_with_the_control_process_is_listed(tmp_path: Path) -> None:
    proc = tmp_path / "p"
    fake(proc, 1, 0, "init", ["init"], "/")
    fake(proc, 50, 1, "claude", ["claude"], "/ctl")  # the control session (an ancestor of us)
    fake(proc, 51, 50, "ddflowmcp", ["ddflowmcp"], "/ctl")  # this process
    fake(proc, 60, 1, "kilo", ["/opt/ddflow-wrappers/kilo", "ddflow notes"], "/home/u/proj")
    rows = scan(proc, own_pid=51)
    # the control session (50) is not external; the independent agent is, though its path and
    # arguments mention ddflow and it shares pid 1 with the control process
    assert [(r.harness, r.pid) for r in rows] == [("kilo", 60)]


def test_external_rows_view_the_knob_and_ended_entries(repo, monkeypatch) -> None:
    import time

    from ddflow.api import lane_views as LV
    from ddflow.api._base import _load
    from ddflow.services.lanes import registry as REG

    REG.write(
        REG.Entry(lane="old", repo=str(repo), state=REG.ENDED, lane_pid=7777, supervisor_pid=7777)
    )
    seen: dict = {}

    def fake_scan(names, procs, **k):
        seen.update(k)
        return [X.External("kilo", 4242, str(repo))]

    monkeypatch.setattr(X, "scan", fake_scan)
    table = FakeProcTable()
    monkeypatch.setenv("DDFLOW_LANES_SHOW_EXTERNAL", "true")
    _log, cfg, st = _load(repo, "")
    assert [r.pid for r in LV.external_rows(repo, cfg, st, time.time(), table)] == [4242]
    assert 7777 not in seen["skip_pids"]  # an ended entry's pid may belong to anyone now
    cfg.lanes.show_external = False
    assert LV.external_rows(repo, cfg, st, time.time(), table) == []


def test_lanes_cli_always_carries_the_external_field(repo) -> None:
    import json

    from _cli_helpers import run_cli

    code, out, err = run_cli(repo, "lanes", "--json")
    assert code in (0, 2), err
    assert isinstance(json.loads(out)["external"], list)


def test_control_sessions_helpers_are_not_external(tmp_path: Path) -> None:
    proc = tmp_path / "p"
    fake(proc, 1, 0, "init", ["init"], "/")
    fake(proc, 50, 1, "claude", ["claude"], "/ctl")
    fake(proc, 51, 50, "ddflowmcp", ["ddflowmcp"], "/ctl")  # this process
    fake(proc, 52, 50, "claude", ["claude", "--helper"], "/ctl")  # another child of the control
    fake(proc, 60, 1, "claude", ["claude"], "/other")  # an unrelated session
    assert [r.pid for r in scan(proc, own_pid=51)] == [60]


def test_interpreter_options_before_the_script_are_skipped(tmp_path: Path) -> None:
    proc = tmp_path / "p"
    fake(proc, 10, 1, "node", ["node", "--max-old-space-size=4096", "/opt/kilo"], "/a")
    assert [r.pid for r in scan(proc)] == [10]


def test_text_of_lanes_view_carries_ledger_and_external_section(repo) -> None:
    from ddflow.api import lane_views as LV

    data = {"text": "LANE  ROW", "external": []}
    row = X.External("kilo", 9, "/x")
    import ddflow.api.lane_views as mod

    orig = mod.external_rows
    mod.external_rows = lambda *a, **k: [row]
    try:
        assert LV._add_external(data, repo, object(), object(), 0.0) is True
    finally:
        mod.external_rows = orig
    assert data["text"].startswith("LANE  ROW\n") and "EXTERNAL" in data["text"]
    assert data["external"][0]["pid"] == 9


def test_external_rows_never_turn_no_lanes_into_success(repo, monkeypatch) -> None:
    """Exit 2 stays 'no lanes': sessions of the host do not make the answer depend on the host."""
    from ddflow.api import lane_views as LV

    monkeypatch.setattr(LV, "external_rows", lambda *a, **k: [X.External("kilo", 9, "/x")])
    out = LV.lanes(repo)
    assert out.exit == 2 and out.data["external"][0]["pid"] == 9


def test_unavailable_host_gets_a_structured_note_with_the_next_step(repo, monkeypatch) -> None:
    from ddflow.api import lane_views as LV
    from ddflow.api._base import _load

    monkeypatch.setenv("DDFLOW_LANES_SHOW_EXTERNAL", "true")
    _log, cfg, st = _load(repo, "")
    data = {"text": ""}
    assert LV._add_external(data, repo, cfg, st, 0.0, FakeProcTable(available=False)) is False
    assert data["external"] == [] and "ps -u" in data["external_note"]
    assert "EXTERNAL: not available" in data["text"]
    quiet = {"text": ""}
    LV._add_external(quiet, repo, cfg, st, 0.0, FakeProcTable())  # available, nothing running
    assert quiet["external_note"] == "" and quiet["external"] == []


def test_interpreter_options_with_a_separate_value_and_deno_run(tmp_path: Path) -> None:
    proc = tmp_path / "p"
    fake(proc, 10, 1, "node", ["node", "-r", "dotenv/config", "/opt/kilo"], "/a")
    fake(proc, 11, 1, "deno", ["deno", "run", "/opt/kilo"], "/b")
    assert [r.pid for r in scan(proc)] == [10, 11]


def test_ddflow_itself_is_not_a_session_but_a_session_naming_ddflow_is(tmp_path: Path) -> None:
    proc = tmp_path / "p"
    fake(proc, 10, 1, "python", ["python", "-m", "ddflow", "kilo"], "/a")  # ddflow itself
    fake(proc, 11, 1, "python", ["python", "/x/ddflow", "kilo"], "/a")  # ddflow by path
    fake(proc, 12, 1, "kilo", ["kilo", "ddflow"], "/proj")  # an agent opened on ddflow
    fake(proc, 13, 1, "node", ["node", "/opt/kilo", "--prompt", "ddflow"], "/proj2")
    assert [r.pid for r in scan(proc)] == [12, 13]


def test_the_earliest_name_wins_not_the_alphabetical_one(tmp_path: Path) -> None:
    proc = tmp_path / "p"
    fake(proc, 10, 1, "node", ["node", "-r", "claude", "/opt/kilo"], "/a")
    # `claude` (an option's value) comes first and wins: documented, informational row
    assert [(r.harness, r.pid) for r in scan(proc)] == [("claude", 10)]
    fake(proc, 11, 1, "node", ["node", "/opt/kilo", "--session", "claude"], "/b")
    assert ("kilo", 11) in [(r.harness, r.pid) for r in scan(proc)]  # the script word is first


def test_a_table_missing_snapshot_is_not_a_proc_table() -> None:
    class Partial:
        def available(self) -> bool:
            return True

    assert not isinstance(Partial(), PS.ProcTable)
    assert isinstance(FakeProcTable(), PS.ProcTable)
