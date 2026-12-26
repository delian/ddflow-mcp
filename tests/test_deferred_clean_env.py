"""The detached whole-suite run belongs to no lane (B-deferred-env).

A merge starts it, so it used to run as the merging lane: with that lane's name in the log and its
temporary folder, which the lane may clean while the run still reads it. It now has a name, and so a
temporary folder of the project, of its own, and commits its own events when it ends.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from helpers import git as _git
from test_deferred_settlement import _outcome, project  # noqa: F401 -- project: a fixture

from ddflow.api._base import _load
from ddflow.services import deferred as D
from ddflow.services import jobs
from ddflow.services.ci import deferred_run as DR

TEMP = ("TMPDIR", "TMP", "TEMP", "PYTEST_DEBUG_TEMPROOT")
IDENTITY = ("DDFLOW_AGENT", "DDFLOW_AGENT_FAMILY", "DDFLOW_SESSION_ID", "CLAUDE_CODE_SESSION_ID")
WAIT_S = 120
RUN_AGENT = "deferred-run"


@pytest.fixture
def lane(tmp_path, monkeypatch):
    """This process as a lane that lands work: a temporary folder and a name of its own."""
    folder = tmp_path / "lane-tmp"
    folder.mkdir()
    for name in TEMP:
        monkeypatch.setenv(name, str(folder))
    for name in IDENTITY:
        monkeypatch.setenv(name, "lane-x")
    return folder


def _start(repo: Path, cfg) -> str:
    """Start the run the way a merge does, and wait until it has ended: its log."""
    assert DR.start_if_due(repo, cfg, now=time.time(), idle=True).startswith("started")
    log = repo / ".ddflow" / "local" / DR.RUN_LOG
    end = time.monotonic() + WAIT_S
    while jobs.logged_exit(str(log)) is None:
        assert time.monotonic() < end, log.read_text()
        time.sleep(0.05)
    return log.read_text()


def test_the_temp_folders_and_the_name_of_the_starting_lane_are_not_passed_on(
    tmp_path, monkeypatch, lane
):
    seen = tmp_path / "seen"
    program = tmp_path / "python"
    program.write_text(f'#!/bin/sh\n{{ echo "args: $*"; env; }} > "{seen}"\n')
    program.chmod(0o755)
    monkeypatch.setattr(DR, "sys", NS(executable=str(program)))
    monkeypatch.setenv("KEPT_BY_THE_RUN", "yes")
    repo = tmp_path / "repo"
    (repo / ".ddflow").mkdir(parents=True)
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1.0))
    ci = NS(
        full_suite_interval_s=60,
        full_suite_max_wait_s=86400,
        full_suite_backoff_s=0,
        timeout_s=3600,
        suite_queue_grace_s=30,
    )
    _start(repo, NS(ci=ci))
    args, *env = seen.read_text().splitlines()
    names = {line.split("=", 1)[0] for line in env}
    assert not names & {*TEMP, *IDENTITY}
    assert "KEPT_BY_THE_RUN" in names, "only what names the lane is dropped"
    assert f"--agent {RUN_AGENT}" in args and "ci deferred --run" in args


def test_the_run_uses_its_own_temp_folder_and_commits_its_own_events(
    repo, project, tmp_path, monkeypatch, lane  # noqa: F811
):  # fmt: skip
    where = tmp_path / "where"
    project(
        "A",
        {
            "tests/test_where.py": "import pathlib, tempfile\n\n\ndef test_where():\n"
            f"    pathlib.Path({str(where)!r}).write_text(tempfile.gettempdir())\n"
        },
    )
    DR.store_for(repo).add(D.Request("A", _git(repo, "rev-parse", "HEAD").strip(), 1.0))
    monkeypatch.setenv("PYTHONPATH", str(Path(DR.__file__).parents[3]))
    said = _start(repo, _load(repo, "")[1])
    assert _outcome(repo, "A") == "passed", said
    own = repo / ".ddflow" / "local" / "tmp" / RUN_AGENT
    used = Path(where.read_text())
    assert used == own or own in used.parents, f"{used}\n{said}"
    assert not list(lane.iterdir()), "nothing of the run is in the lane's folder"
    shard = f".ddflow/events/{RUN_AGENT}.jsonl"
    assert (repo / shard).is_file(), sorted(p.name for p in (repo / ".ddflow/events").iterdir())
    assert _git(repo, "status", "--porcelain", "--", shard).strip() == "", said
