"""`ddflow cleanup --tmp` in a project: who lives, what it answers, and the command. The rules of what may go
are in `test_tmp_sweep`."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli
from test_tmp_sweep import DAY, _run, needs_proc

from ddflow.adapters import proc
from ddflow.api import cleanup_tmp as CT
from ddflow.api import operations as A
from ddflow.api._base import _load
from ddflow.config import Config
from ddflow.services import tmpleft as TL
from ddflow.services import tmproot as TR
from ddflow.services import tmpsweep as SW


def _root(repo: Path) -> Path:
    installed_project(repo)
    return TR.shared_root(repo, Config.load(repo))


@needs_proc
def test_it_lists_then_removes_and_plain_cleanup_never_does(repo):
    run = _run(_root(repo), "old-lane")
    assert A.cleanup(repo, apply=True, agent="me").exit in (0, 2) and run.exists()
    said = A.cleanup(repo, tmp=True, agent="me")
    assert said.exit == 0 and run.exists()
    assert [lane["lane"] for lane in said.data["lanes"]] == ["old-lane"]
    assert said.data["bytes"] == 1000 and not said.data["removed"]
    said = A.cleanup(repo, tmp=True, apply=True, agent="me")
    assert said.exit == 0 and said.data["removed"] == ["old-lane/pytest-of-me/pytest-0"]
    assert not run.exists() and A.cleanup(repo, tmp=True, agent="me").exit == 2


@needs_proc
def test_the_callers_lane_a_lease_holder_and_one_that_wrote_lately_are_live(repo):
    """One of them has a name that is written differently as a folder and as a log file."""
    root = _root(repo)
    run_cli(repo, "task", "add", "T1", "--title", "a", "--globs", "a.py", agent="holder")
    assert run_cli(repo, "claim", "T1", "--no-worktree", agent="holder")[0] == 0
    odd = "writer:of/" + "long" * 20
    run_cli(repo, "session", "note", "--text", "here", agent=odd)
    runs = {n: _run(root, TR.lane_name(n)) for n in ("me", "holder", odd, "old")}
    said = A.cleanup(repo, tmp=True, apply=True, agent="me")
    assert {n for n, r in runs.items() if r.exists()} == {"me", "holder", odd}, said.data


@needs_proc
def test_a_lease_alone_makes_its_holder_live(repo):
    """No other sign of life: the holder wrote nothing for longer than the quiet time."""
    _root(repo)
    run_cli(repo, "task", "add", "T1", "--title", "a", "--globs", "a.py", agent="holder")
    assert run_cli(repo, "claim", "T1", "--no-worktree", agent="holder")[0] == 0
    _log, cfg, st = _load(repo, "me")
    live = SW.live_lanes(repo, cfg, st, [], "me", quiet_after_s=DAY)
    assert "lease on T1" in live["holder"] and set(live) == {"me", "holder"}


@needs_proc
def test_a_lane_whose_process_works_in_its_folder_is_live(repo):
    run = _run(_root(repo), "quiet")
    with proc.popen([sys.executable, "-c", "input()"], cwd=run.parents[1], stdin=proc.PIPE) as p:
        said = A.cleanup(repo, tmp=True, apply=True, agent="me")
        p.communicate(b"\n")
    assert run.exists() and "works in it" in str(said.data["lanes"])


@needs_proc
def test_a_removal_that_failed_is_no_success(repo, monkeypatch):
    _run(_root(repo), "old")
    monkeypatch.setattr(TL.IFS, "rmtree_owned", lambda *_a, **_k: None)
    said = A.cleanup(repo, tmp=True, apply=True, agent="me")
    assert said.exit == 1 and "1 could not be removed" in said.reason
    assert said.data["lanes"][0]["lane"] == "old"


@pytest.mark.parametrize("how", ["knob", "same folder", "inside the root"])
def test_the_system_temp_folder_is_never_swept(repo, monkeypatch, how):
    root = _root(repo)
    run = _run(root, "old")
    if how == "knob":
        monkeypatch.setenv("DDFLOW_TMP_ALLOW_SYSTEM", "true")
    else:  # inside it: a root such as / would make the system's folder a lane's
        system = root if how == "same folder" else root / "old"
        monkeypatch.setattr(CT.fsio, "system_temp_root", lambda: system)
    said = A.cleanup(repo, tmp=True, apply=True, agent="me")
    assert said.exit == 2 and "system temp" in said.reason and run.exists()


@needs_proc
def test_a_long_list_is_cut_and_its_sums_are_not(repo, monkeypatch):
    """476 lanes on the host this was made for: more than an MCP client takes."""
    root = _root(repo)
    for n in range(5):
        _run(root, f"old-{n}")
        _run(root, "old-0", f"pytest-{n + 1}")
    monkeypatch.setenv("DDFLOW_OUTPUT_MAX_ROWS", "0")  # 0 lifts the cap
    said = A.cleanup(repo, tmp=True, agent="me").data
    assert len(said["lanes"]) == 5 and not said["cut"]
    monkeypatch.setenv("DDFLOW_OUTPUT_MAX_ROWS", "2")
    said = A.cleanup(repo, tmp=True, agent="me").data
    assert [(lane["lane"], lane["count"]) for lane in said["lanes"]] == [("old-0", 6), ("old-1", 1)]
    assert sum(len(lane["goes"]) for lane in said["lanes"]) == 2  # of all lanes together
    assert (said["may_go"], said["bytes"], said["cut"]) == (10, 10_000, True)
    assert "[output].max_rows" in CT.text(said, False) and "old-0: 6 may go" in CT.text(said, False)
    said = A.cleanup(repo, tmp=True, apply=True, agent="me").data
    assert len(said["removed"]) == 2 and said["removed_count"] == 10 and said["cut"]


def test_long_names_do_not_pass_the_limit_in_characters():
    lanes = [
        SW.LaneLeft(f"{n}-" + "l" * 200, [f"pytest-of-{'u' * 200}/pytest-{n}"], [])
        for n in range(90)
    ]
    data = CT.bounded(SW.Sweep(lanes), (50, 5000), "r" * 900)
    assert len(json.dumps({"root": "r" * 900, **data}, indent=2)) <= 5000 and data["cut"]
    assert data["lanes"] and data["may_go"] == 90
    assert len(CT.bounded(SW.Sweep(lanes), (50, 0), "")["lanes"]) == 50, "0 lifts it"
    least = CT.bounded(SW.Sweep(lanes[:1]), (50, 400), "")
    assert not least["lanes"] and least["cut"] and least["may_go"] == 1, (
        "one row is too long: the sums"
    )


@pytest.mark.parametrize("item", ["one", None])
def test_a_root_that_cannot_be_read_says_so_in_the_answer_too(repo, monkeypatch, item):
    """The reason is not in the JSON: without this it reads like a folder that is not there."""
    _run(_root(repo), "one")

    def shut(_d: Path) -> bool:
        raise PermissionError(13, "no")

    monkeypatch.setattr(SW, "is_folder", shut)
    said = A.cleanup(repo, tmp=True, item=item, agent="me")
    assert said.exit == 2 and "cannot be read" in said.data["unknown"]


def test_the_longest_answer_fits_a_client(monkeypatch):
    """Rows times rows: 50 lanes with 50 names and 50 reasons each."""
    why = "no owner marker, and not looked through: no time left"
    lanes = [
        SW.LaneLeft(f"lane-{n}", [f"pytest-of-me/pytest-{m}" for m in range(90)]) for n in range(90)
    ]
    for lane in lanes:
        lane.kept = [{"name": f"pytest-of-me/pytest-{m}", "why": why} for m in range(90)]
    got = SW.Sweep(lanes, [f"lane/pytest-of-me/pytest-{n}" for n in range(9000)])
    data = CT.body(got, Config().output.max_rows)
    assert len(json.dumps(data, indent=2)) < Config().output.max_chars and data["cut"]
    assert data["may_go"] == 8100 and data["removed_count"] == 9000


@needs_proc
@pytest.mark.parametrize("apply", [False, True], ids=["list", "apply"])
def test_a_sweep_that_cannot_tell_who_lives_is_no_success(repo, monkeypatch, apply):
    """Exit 2, could not run: never 0 with "0 left"."""
    run = _run(_root(repo), "old")
    monkeypatch.setattr(SW.procscan, "available", lambda: False)
    said = A.cleanup(repo, tmp=True, apply=apply, agent="me")
    assert said.exit == 2 and run.exists() and "no process table" in said.reason
    assert [lane["lane"] for lane in said.data["lanes"]] == ["old"]
    assert " left for the next pass" not in CT.text(said.data, apply)


@needs_proc
def test_one_folder_by_name_and_a_name_that_is_none(repo):
    root = _root(repo)
    one, other = _run(root, "one"), _run(root, "other")
    said = A.cleanup(repo, tmp=True, item="one", apply=True, agent="me")
    assert said.exit == 0 and not one.exists() and other.exists()
    outside = _run(root.parent, "elsewhere")
    for name in (
        "nobody",
        "../one",
        "",
        ".",
        "..",
        "../elsewhere",
        "on*",
        str(outside.parents[1]),
        "one\0",
    ):
        said = A.cleanup(repo, tmp=True, item=name, apply=True, agent="me")
        assert said.exit == 2 and "no folder" in said.reason, name
        assert other.exists() and outside.exists() and not said.data["removed"], name


@needs_proc
def test_the_name_of_a_live_lane_deletes_nothing(repo):
    root = _root(repo)
    run_cli(repo, "task", "add", "T1", "--title", "a", "--globs", "a.py", agent="holder")
    assert run_cli(repo, "claim", "T1", "--no-worktree", agent="holder")[0] == 0
    for name in ("holder", "me"):
        run = _run(root, name)
        said = A.cleanup(repo, tmp=True, item=name, apply=True, agent="me")
        assert run.exists() and not said.data["removed"], said.data
        assert said.data["lanes"][0]["kept"][0]["name"] == SW.WHOLE


def test_it_does_not_mix_with_the_worktree_options(repo):
    _root(repo)
    for more in ({"force": True}, {"approval": "Q1"}):
        assert A.cleanup(repo, tmp=True, agent="me", **more).exit == 3


@needs_proc
def test_the_command_says_what_may_go_and_what_stays(repo):
    root = _root(repo)
    _run(root, "old-lane")
    _run(root, "me")
    code, out, err = run_cli(repo, "cleanup", "--tmp", agent="me")
    assert code == 0 and "old-lane: 1 may go, 1000 B" in out, out + err
    assert "it is your own lane's" in out and "Nothing was removed" in out
    code, out, err = run_cli(repo, "--json", "cleanup", "--tmp", "--apply", agent="me")
    assert code == 0 and json.loads(out)["removed"] == ["old-lane/pytest-of-me/pytest-0"], err
