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
    assert data["removed"] == []
    assert {"name": "pytest-of-someone/pytest-7", "why": "a live pytest run owns it"} in data[
        "kept"
    ]


def test_a_removal_that_fails_is_kept_not_reported_removed(repo, monkeypatch):
    from ddflow.infra import fsio as IFS

    _init(repo)
    lane = _lane(repo)
    run = lane / "pytest-of-someone" / "pytest-3"
    run.mkdir(parents=True)
    monkeypatch.setattr(IFS, "rmtree_owned", lambda *_a, **_k: None)  # a silent failure
    from ddflow.services.cleanup import plan as PL

    removed, kept = TR.clean_lane(repo, lane, TR.ScratchRule("ddflow-ci.", Path, PL._owner_alive))

    assert removed == []
    assert kept and "could not be removed" in kept[0]["why"]
