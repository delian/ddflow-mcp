"""Bc79d8ff702: a lane over its temp cap has a sanctioned way to remove its own leftovers.

Seen 2026-11-26: `ddflow ci run` refused (exit 2) because the lane's temp folder was over
[tmp].max_bytes -- a killed ci run's scratch tree and old pytest run directories -- while
`ddflow work tmp` only reported, and the forbidden-commands hook refuses `rm -rf` under
`.ddflow/local/tmp/<lane>`. `ddflow work tmp --clean` now removes what is provably a leftover
of this lane (a pytest run directory no live process owns; a ci scratch tree whose owner
process is gone) and keeps everything else, saying why.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.services import tmproot as TR


def _init(repo: Path) -> None:
    run_cli(repo, "init")


def _lane(repo: Path) -> Path:
    import json

    code, out, err = run_cli(repo, "--json", "work", "tmp", agent="lane-a")
    assert code == 0, out + err
    lane = Path(json.loads(out)["lane_dir"])
    lane.mkdir(parents=True, exist_ok=True)
    return lane


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


#: The liveness rule reads /proc (a host without it judges every owner unknown, never gone).
needs_proc = pytest.mark.skipif(
    not Path("/proc/self/stat").exists(), reason="no /proc on this host"
)


@needs_proc
def test_clean_removes_dead_pytest_runs_and_keeps_a_live_one(repo):
    _init(repo)
    lane = _lane(repo)
    base = lane / "pytest-of-someone"
    dead, live = base / "pytest-1", base / "pytest-2"
    for d in (dead, live):
        d.mkdir(parents=True)
        (d / "big").write_bytes(b"x" * 4096)
    (dead / f"{TR.RUN_MARK}{_dead_pid()}").write_text("")
    (live / f"{TR.RUN_MARK}{os.getpid()}").write_text("")

    code, out, err = run_cli(repo, "work", "tmp", "--clean", agent="lane-a")

    assert code == 0, out + err
    assert not dead.exists(), "a pytest run no live process owns is a leftover"
    assert live.exists(), "a live run's directory is never removed"
    assert "pytest-1" in out


@needs_proc
def test_clean_removes_a_scratch_tree_whose_owner_is_gone_and_keeps_a_live_owners(repo):
    _init(repo)
    lane = _lane(repo)
    gone, alive = lane / "ddflow-ci.gone1", lane / "ddflow-ci.live1"
    for d in (gone, alive):
        d.mkdir()
        (d / "f").write_text("tree")
    (lane / "ddflow-ci.gone1.owner").write_text(f"{_dead_pid()} 1")
    start = Path(f"/proc/{os.getpid()}/stat").read_text().rsplit(")", 1)[1].split()[19]
    (lane / "ddflow-ci.live1.owner").write_text(f"{os.getpid()} {start}")

    code, out, err = run_cli(repo, "work", "tmp", "--clean", agent="lane-a")

    assert code == 0, out + err
    assert not gone.exists() and not (lane / "ddflow-ci.gone1.owner").exists()
    assert alive.exists() and (lane / "ddflow-ci.live1.owner").exists()


def test_clean_never_touches_another_lanes_folder(repo):
    from ddflow.config import Config

    _init(repo)
    other = TR.lane_dir(repo, Config.load(repo), "lane-b", create=True)
    run = other / "pytest-of-someone" / "pytest-1"
    run.mkdir(parents=True)
    (run / f"{TR.RUN_MARK}{_dead_pid()}").write_text("")

    code, out, err = run_cli(repo, "work", "tmp", "--clean", agent="lane-a")

    assert code == 0, out + err
    assert run.exists()


def test_an_unfinished_scan_says_it_could_not_measure_and_names_the_clean(tmp_path, monkeypatch):
    from ddflow.config import Config

    repo = tmp_path / "proj"
    cfg = Config()
    cfg.tmp.max_bytes = 10**9
    TR.lane_dir(repo, cfg, "me", create=True)
    monkeypatch.setattr(TR, "usage", lambda p, **k: TR.Usage(3, 3, True, ()))

    try:
        TR.ensure_room(repo, cfg, "me")
    except TR.TmpError as e:
        msg = str(e)
    else:
        raise AssertionError("an unfinished scan is still refused (fail closed)")

    assert "could not finish" in msg and "ddflow work tmp --clean" in msg


def test_clean_names_what_it_kept_and_implies_tmp(repo):
    import json

    _init(repo)
    lane = _lane(repo)
    live = lane / "pytest-of-someone" / "pytest-7"
    live.mkdir(parents=True)
    (live / f"{TR.RUN_MARK}{os.getpid()}").write_text("")

    code, out, err = run_cli(repo, "--json", "work", "path", "--clean", agent="lane-a")

    assert code == 0, out + err
    data = json.loads(out)
    assert "pytest-of-someone/pytest-7" not in data["removed"]
    assert {"name": "pytest-of-someone/pytest-7", "why": "a live pytest run owns it"} in data[
        "kept"
    ]


def test_a_removal_that_fails_is_kept_not_reported_removed(repo, monkeypatch):
    from ddflow.infra import fsio as IFS

    _init(repo)
    lane = _lane(repo)
    run = lane / "pytest-of-someone" / "pytest-3"
    run.mkdir(parents=True)
    (run / f"{TR.RUN_MARK}{_dead_pid()}").write_text("")
    monkeypatch.setattr(IFS, "rmtree_owned", lambda *_a, **_k: None)  # a silent failure
    from ddflow.services.cleanup import plan as PL

    removed, kept = TR.clean_lane(
        repo, lane, TR.ScratchRule("ddflow-ci.", Path, PL._owner_alive), now=1e12, quiet_after_s=0
    )

    assert "pytest-of-someone/pytest-3" not in removed
    [stays] = kept
    assert stays["why"] == "could not be removed (permissions or I/O)"
    assert (lane / stays["name"]).is_dir(), "named as it is called now"


@needs_proc
def test_a_registered_scratch_worktree_of_a_dead_run_loses_its_registration(repo):
    _init(repo)
    lane = _lane(repo)
    tree = lane / "ddflow-ci.reg1"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(tree), "HEAD"], check=True
    )
    (lane / "ddflow-ci.reg1.owner").write_text(f"{_dead_pid()} 1")

    code, out, err = run_cli(repo, "work", "tmp", "--clean", agent="lane-a")

    assert code == 0, out + err
    listed = subprocess.run(
        ["git", "-C", str(repo), "worktree", "list", "--porcelain"], capture_output=True, text=True
    ).stdout
    assert not tree.exists() and "ddflow-ci.reg1" not in listed


def test_an_unreadable_pytest_folder_is_named_and_the_clean_goes_on(repo):
    _init(repo)
    lane = _lane(repo)
    locked = lane / "pytest-of-locked"
    locked.mkdir()
    (locked / "pytest-1").mkdir()
    locked.chmod(0o111)
    try:
        _removed, kept = TR.clean_lane(
            repo,
            lane,
            TR.ScratchRule("ddflow-ci.", Path, lambda _d: None),
            now=1e12,
            quiet_after_s=0,
        )
    finally:
        locked.chmod(0o755)

    if os.geteuid() == 0:  # root reads it anyway
        return
    assert {"name": "pytest-of-locked", "why": "could not be read (permissions)"} in kept


def test_a_markerless_pytest_run_that_cannot_be_read_whole_is_kept(repo):
    """B00c5d4aeaf: what changed lately may be in the part nobody could read. It counted as unchanged, and the
    run was deleted."""
    _init(repo)
    run = _lane(repo) / "pytest-of-other" / "pytest-1"
    shut = run / "shut"
    shut.mkdir(parents=True)
    (run / "seen").write_text("x")
    for p in (run / "seen", shut, run):  # all that can be seen is long quiet
        os.utime(p, (0, 0))
    shut.chmod(0)
    try:
        if os.access(shut, os.R_OK):
            pytest.skip("this user may read every folder")
        code, out, err = run_cli(repo, "work", "tmp", "--clean", agent="lane-a")
        assert code == 0, out + err
        assert (run / "seen").exists(), "deleted, although a part of it could not be read"
    finally:
        if shut.exists():
            shut.chmod(0o755)
    assert "could not be read" in out


def test_a_markerless_pytest_run_that_changed_recently_is_kept(repo):
    """Another project's pytest writes no .run-<pid> marker: absence is not proof it is dead."""
    _init(repo)
    lane = _lane(repo)
    fresh = lane / "pytest-of-other" / "pytest-1"
    fresh.mkdir(parents=True)
    (fresh / "in-use").write_text("x")

    code, out, err = run_cli(repo, "work", "tmp", "--clean", agent="lane-a")

    assert code == 0, out + err
    assert fresh.exists()
    assert "no owner marker and changed recently" in out


def test_with_no_quiet_period_a_markerless_run_is_never_removed(repo):
    _init(repo)
    lane = _lane(repo)
    old = lane / "pytest-of-other" / "pytest-2"
    old.mkdir(parents=True)
    os.utime(old, (0, 0))

    _removed, kept = TR.clean_lane(
        repo, lane, TR.ScratchRule("ddflow-ci.", Path, lambda _d: None), now=1e12, quiet_after_s=0
    )

    assert old.exists() and any(k["name"] == "pytest-of-other/pytest-2" for k in kept)


def test_clean_on_a_system_temp_root_says_so_and_exits_2(repo, monkeypatch):
    _init(repo)
    monkeypatch.delenv("DDFLOW_TMP_ROOT", raising=False)
    monkeypatch.delenv("DDFLOW_TMP_ALLOW_SYSTEM", raising=False)
    code, _out, err = run_cli(repo, "config", "--set", "tmp.allow_system", "true")
    assert code == 0, err

    code, out, err = run_cli(repo, "work", "tmp", "--clean", agent="lane-a")

    assert code == 2, out + err
    assert "not ddflow's to clean" in out + err
    assert "Traceback" not in out + err
