"""HYB-co-visibility: user-run sessions of known harnesses show as read-only external rows.

Two fake processes of one harness (kilo): one user-run, one ddflow lane (a registered pid)."""

from __future__ import annotations

from pathlib import Path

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


def test_user_run_session_listed_lane_and_others_not(tmp_path: Path) -> None:
    rows = X.scan(NAMES, proc=world(tmp_path), uid=ME, skip_pids=[200])
    assert [(r.harness, r.pid, r.cwd) for r in rows] == [("kilo", 100, "/home/u/proj")]


def test_without_the_lane_pid_its_runner_would_show(tmp_path: Path) -> None:
    rows = X.scan(NAMES, proc=world(tmp_path), uid=ME)
    assert sorted(r.pid for r in rows) == [100, 200]  # why the lane registry is the exclusion


def test_child_of_the_same_harness_is_the_same_session(tmp_path: Path) -> None:
    proc = tmp_path / "p"
    fake(proc, 10, 1, "kilo", ["kilo"], "/a")
    fake(proc, 11, 10, "kilo", ["kilo", "worker"], "/a")
    assert [r.pid for r in X.scan(NAMES, proc=proc, uid=ME)] == [10]


def test_item_attached_from_the_live_lease_worktree(tmp_path: Path) -> None:
    rows = X.scan(NAMES, proc=world(tmp_path), uid=ME, skip_pids=[200])
    got = X.attach_items(rows, [("T1", "/home/u/proj", "user-kilo"), ("T0", "/home", "other")])
    assert (got[0].item, got[0].holder) == ("T1", "user-kilo")  # the deepest tree wins
    assert "item T1" in X.render(got) and "read-only" in X.render(got)
    assert X.attach_items(rows, [])[0].item == ""


def test_no_proc_is_an_empty_scan_not_an_error(tmp_path: Path) -> None:
    assert X.scan(NAMES, proc=tmp_path / "missing", uid=ME) == []
    assert X.render([]) == ""


def test_scan_never_touches_the_session_home(tmp_path: Path) -> None:
    proc = world(tmp_path)
    home = tmp_path / "userhome"
    (home / ".kilo").mkdir(parents=True)
    (home / ".kilo" / "auth.json").write_text("secret")
    X.scan(NAMES, proc=proc, uid=ME)
    assert (home / ".kilo" / "auth.json").read_text() == "secret"  # nothing read or written there
    assert sorted(p.name for p in home.iterdir()) == [".kilo"]


def test_limit_caps_the_rows(tmp_path: Path) -> None:
    proc = tmp_path / "p"
    for i in range(5):
        fake(proc, 10 + i, 1, "kilo", ["kilo"], "/a")
    assert len(X.scan(NAMES, proc=proc, uid=ME, limit=2)) == 2


def test_external_rows_view_and_the_knob(repo, monkeypatch) -> None:
    import time

    from ddflow.api import lane_views as LV
    from ddflow.api._base import _load
    from ddflow.services.lanes import external as ext

    row = ext.External("kilo", 4242, str(repo), "", "")
    monkeypatch.setattr(ext, "scan", lambda *a, **k: [row])
    _log, cfg, st = _load(repo, "")
    assert [r.pid for r in LV.external_rows(repo, cfg, st, time.time())] == [4242]
    cfg.lanes.show_external = False
    assert LV.external_rows(repo, cfg, st, time.time()) == []


def test_lanes_cli_always_carries_the_external_field(repo) -> None:
    import json

    from _cli_helpers import run_cli

    code, out, err = run_cli(repo, "lanes", "--json")
    assert code in (0, 2), err
    assert isinstance(json.loads(out)["external"], list)


def test_session_sharing_an_ancestor_with_the_control_process_is_listed(
    tmp_path: Path, monkeypatch
) -> None:
    from ddflow.adapters import proc as PROC

    proc = tmp_path / "p"
    fake(proc, 1, 0, "init", ["init"], "/")
    fake(proc, 50, 1, "claude", ["claude"], "/ctl")  # the control session (an ancestor of us)
    fake(proc, 51, 50, "ddflowmcp", ["ddflowmcp"], "/ctl")  # this process
    fake(proc, 60, 1, "kilo", ["/opt/ddflow-wrappers/kilo", "ddflow notes"], "/home/u/proj")
    monkeypatch.setattr(PROC, "current_pid", lambda: 51)
    rows = X.scan(NAMES, proc=proc, uid=ME)
    # the control session (50) is not external; the independent agent is, though its path and
    # arguments mention ddflow and it shares pid 1 with the control process
    assert [(r.harness, r.pid) for r in rows] == [("kilo", 60)]


def test_ended_lane_entries_do_not_hide_a_reused_pid(tmp_path: Path, repo, monkeypatch) -> None:
    import time

    from ddflow.api import lane_views as LV
    from ddflow.api._base import _load
    from ddflow.services.lanes import external as ext
    from ddflow.services.lanes import registry as REG

    REG.write(
        REG.Entry(lane="old", repo=str(repo), state=REG.ENDED, lane_pid=7777, supervisor_pid=7777)
    )
    seen: dict = {}
    monkeypatch.setattr(ext, "scan", lambda names, **k: seen.update(k) or [])
    _log, cfg, st = _load(repo, "")
    LV.external_rows(repo, cfg, st, time.time())
    assert 7777 not in seen["skip_pids"]
