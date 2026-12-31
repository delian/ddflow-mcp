"""TMP-lane-lifecycle.sweep: `ddflow cleanup --tmp` lists what ended lanes left in their temp folders and
removes it only with --apply. Seen 2026-12-30: 5408 lane folders with more than nine million files, 560 of
them test runs that nobody cleans, as each lane tidies up its own folder alone and an ended lane never does.

Most of these fail on code that deletes too much."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli

from ddflow.adapters import proc, procscan
from ddflow.api import cleanup_tmp as CT
from ddflow.api import operations as A
from ddflow.api._base import _load
from ddflow.config import Config
from ddflow.infra import harness_identity as HI
from ddflow.services import tmpleft as TL
from ddflow.services import tmproot as TR
from ddflow.services import tmpsweep as SW

DAY = 86400.0
#: A pid no process has (past the kernel's highest).
GONE = 2**22 + 1
#: Ten days after the test made its files: every unmarked run is quiet.
LATER = TR.CLOCK.wall() + 10 * DAY

needs_proc = pytest.mark.skipif(not procscan.available(), reason="no process table on this host")


def _run(root: Path, lane: str, name: str = "pytest-0", *, mark: int | None = GONE) -> Path:
    run = root / lane / "pytest-of-me" / name
    (run / "deep").mkdir(parents=True)
    (run / "deep" / "f").write_bytes(b"x" * 1000)
    if mark is not None:
        (run / f"{TR.RUN_MARK}{mark}").write_text("", encoding="utf-8")
    return run


@pytest.fixture
def root(tmp_path) -> Path:
    (tmp_path / "tmp").mkdir()
    return tmp_path / "tmp"


RULE = TR.ScratchRule("ddflow-ci.", lambda d: d.with_name(d.name + ".owner"), lambda _d: False)


def _sweep(root: Path, *, apply: bool = False, live=lambda: {}, limit_s: float = 60.0, **kw):
    return SW.sweep(
        root.parent, root, kw.pop("rule", RULE), live=live, now=kw.pop("now", LATER),
        quiet_after_s=kw.pop("quiet_after_s", DAY), limit_s=limit_s, apply=apply, **kw,
    )  # fmt: skip


def _whys(got) -> str:
    return "; ".join(k["why"] for lane in got.lanes for k in lane.kept)


@needs_proc
def test_it_lists_and_deletes_nothing_without_apply(root):
    runs = [_run(root, "old-a"), _run(root, "old-b", mark=None)]
    got = _sweep(root)
    assert all(r.exists() for r in runs)
    assert {lane.lane: lane.goes for lane in got.lanes} == {
        "old-a": ["pytest-of-me/pytest-0"],
        "old-b": ["pytest-of-me/pytest-0"],
    }
    assert [(lane.bytes, lane.measured) for lane in got.lanes] == [(1000, True)] * 2
    assert not got.removed and got.whole


@needs_proc
def test_apply_removes_what_it_listed_and_nothing_else(root):
    run, tree = _run(root, "old"), root / "old" / "ddflow-ci.x"
    tree.mkdir()
    mine = root / "old" / "notes.txt"
    mine.write_text("a lane's own file", encoding="utf-8")
    got = _sweep(root, apply=True)
    assert not run.exists() and not tree.exists() and mine.exists()
    assert sorted(got.removed) == ["old/ddflow-ci.x", "old/pytest-of-me/pytest-0"]
    assert not list(root.rglob(f"{SW.GONE}*"))


@needs_proc
def test_a_run_whose_owner_lives_stays(root):
    run = _run(root, "old", mark=procscan.snapshot()[0].pid)
    got = _sweep(root, apply=True)
    assert run.exists() and not got.removed and "a live pytest run owns it" in _whys(got)


def test_an_unmarked_run_that_changed_lately_stays(root):
    run = _run(root, "old", mark=None)
    got = _sweep(root, apply=True, now=TR.CLOCK.wall())
    assert run.exists() and "changed recently" in _whys(got)


@needs_proc
def test_the_folder_of_a_live_lane_is_not_touched(root):
    run, other = _run(root, "busy"), _run(root, "old")
    got = _sweep(root, apply=True, live=lambda: {"busy": "it holds a lease"})
    assert run.exists() and not other.exists()
    assert "it holds a lease" in _whys(got)


@needs_proc
def test_a_lane_that_came_to_life_after_the_look_stays(root):
    """The state is read again right before each delete."""
    first, second = _run(root, "old", "pytest-0"), _run(root, "old", "pytest-1")
    asked: list[int] = []

    def live() -> dict[str, str]:
        asked.append(1)
        return {"old": "it holds a lease"} if len(asked) > 2 else {}

    got = _sweep(root, apply=True, live=live)
    assert not first.exists() and second.exists(), got
    assert "it holds a lease" in _whys(got)


@needs_proc
@pytest.mark.parametrize("before", [GONE, None], ids=["dead owner", "no owner"])
def test_a_run_that_got_a_live_owner_after_the_listing_stays(root, before):
    """The owners are read once more right before a removal: a pass may last for hours."""
    run, asked = _run(root, "old", mark=before), []

    def live() -> dict[str, str]:
        asked.append(1)
        if len(asked) == 2:  # the question right before the removal
            (run / f"{TR.RUN_MARK}{procscan.snapshot()[0].pid}").write_text("", encoding="utf-8")
        return {}

    got = _sweep(root, apply=True, live=live)
    assert run.exists() and not got.removed and "a live pytest run owns it" in _whys(got)


@needs_proc
@pytest.mark.parametrize("where", ["test_new", "popen-gw0/test_new"])
def test_a_run_without_an_owner_that_began_again_during_the_look_stays(root, where):
    """The look through a million files takes minutes: what is new in the run is asked once more."""
    run, asked = _run(root, "old", mark=None), []
    (run / "popen-gw0").mkdir()
    quiet_since = TR.CLOCK.wall() + 0.05
    while TR.CLOCK.wall() <= quiet_since + 0.05:  # a file is dated some milliseconds behind
        pass

    def live() -> dict[str, str]:
        asked.append(1)
        if len(asked) == 2:
            (run / where).mkdir()
        return {}

    now = TR.CLOCK.wall()
    got = _sweep(root, apply=True, live=live, now=now, quiet_after_s=now - quiet_since)
    assert run.exists() and not got.removed and "changed recently" in _whys(got)


@needs_proc
def test_a_lane_cleaning_itself_reads_the_owners_right_before_too(root, monkeypatch):
    first, second = _run(root, "me", "pytest-0"), _run(root, "me", "pytest-1")
    real = TL.remove

    def remove(*a) -> str:
        (second / f"{TR.RUN_MARK}{procscan.snapshot()[0].pid}").write_text("", encoding="utf-8")
        return real(*a)

    monkeypatch.setattr(TL, "remove", remove)
    TR.clean_lane(root.parent, root / "me", RULE, now=LATER, quiet_after_s=DAY)
    assert not first.exists() and second.exists()


def test_declared_agents_that_cannot_be_read_are_not_none(tmp_path, monkeypatch):
    monkeypatch.setattr(HI, "_dir", lambda _repo: tmp_path / "ids")
    assert HI.running(tmp_path) == set(), "nobody has declared anything yet"
    (tmp_path / "ids").write_text("not a folder", encoding="utf-8")
    assert HI.running(tmp_path) is None


@needs_proc
def test_when_nobody_can_say_which_lanes_live_everything_stays(root):
    run = _run(root, "old")

    def live() -> dict[str, str]:
        raise SW.CannotTell("the process table cannot be read")

    for apply in (False, True):
        got = _sweep(root, apply=apply, live=live)
        assert run.exists() and not got.removed and not got.lanes[0].goes
        assert "the process table cannot be read" in _whys(got)


@needs_proc
@pytest.mark.parametrize("what", ["run", "half removed", "tree", "unreadable"])
def test_a_folder_nobody_can_judge_is_named_whatever_is_in_it(root, monkeypatch, what):
    lane = root / "old"
    if what in ("run", "unreadable"):
        base = _run(root, "old").parent
    elif what == "tree":
        (lane / "ddflow-ci.x").mkdir(parents=True)
    else:
        (lane / f"{SW.GONE}01234567-89ab-cdef-0123-456789abcdef").mkdir(parents=True)
    if what == "unreadable":
        real = Path.iterdir

        def iterdir(self: Path):
            if self == base:
                raise PermissionError(13, "no")
            return real(self)

        monkeypatch.setattr(Path, "iterdir", iterdir)

    def live() -> dict[str, str]:
        raise SW.CannotTell("no process table")

    got = _sweep(root, live=live)
    assert [x.lane for x in got.lanes] == ["old"] and "no process table" in _whys(got)


@needs_proc
@pytest.mark.parametrize("where", ["lane", "base", "run"])
def test_no_link_is_followed_out_of_the_root(root, where):
    outside = _run(root.parent / "elsewhere", "theirs")
    link = {
        "lane": root / "old",
        "base": root / "old" / "pytest-of-me",
        "run": root / "old" / "pytest-of-me" / "pytest-0",
    }[where]
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(
        {"lane": outside.parents[1], "base": outside.parent, "run": outside}[where],
        target_is_directory=True,
    )
    got = _sweep(root, apply=True)
    assert outside.is_dir() and link.is_symlink() and not got.removed


@needs_proc
@pytest.mark.parametrize("name", ["cache", "s", "cache.gone-1"])
def test_a_shared_folder_is_never_swept_and_a_lane_of_its_name_is_not_hidden(root, name):
    """An agent may be called so: its folder is then the shared one, and nobody can tell them apart."""
    (root / name / "uv").mkdir(parents=True)
    assert not _sweep(root).lanes, "no word about the caches themselves"
    run = _run(root, name)
    got = _sweep(root, apply=True)
    assert run.exists() and not got.removed and "shared folder" in _whys(got)


@needs_proc
def test_a_root_that_cannot_be_listed_is_not_an_empty_one(root, monkeypatch):
    run, real = _run(root, "old"), Path.iterdir

    def iterdir(self: Path):
        if self == root:
            raise PermissionError(13, "no")
        return real(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    got = _sweep(root, apply=True)
    monkeypatch.undo()
    assert run.exists() and "cannot be read" in got.unknown


@needs_proc
def test_a_root_whose_folders_cannot_be_asked_for_is_not_an_empty_one(root, monkeypatch):
    """Readable, but not to be entered: its names are there, and `is_dir` says no to each."""
    run, real = _run(root, "old"), Path.lstat

    def lstat(self: Path):
        if self.parent == root:
            raise PermissionError(13, "no")
        return real(self)

    monkeypatch.setattr(Path, "lstat", lstat)
    got = _sweep(root, apply=True)
    monkeypatch.undo()
    assert run.exists() and "cannot be read" in got.unknown


def test_the_sum_is_at_least_when_a_size_could_not_be_read():
    lane = SW.LaneLeft("old", ["pytest-of-me/pytest-0"], measured=False)
    data = CT.body(SW.Sweep([lane]), 50)
    assert "may go, at least 0 B" in CT.text(data, False).splitlines()[-1], CT.text(data, False)


@needs_proc
def test_only_the_named_folder(root):
    one, other = _run(root, "one"), _run(root, "other")
    got = _sweep(root, apply=True, only="one")
    assert not one.exists() and other.exists() and [x.split("/")[0] for x in got.removed] == ["one"]


@needs_proc
def test_a_folder_that_cannot_be_read_is_kept_and_named(root, monkeypatch):
    run = _run(root, "old")
    real = Path.iterdir

    def iterdir(self: Path):
        if self == run.parent:
            raise PermissionError(13, "no")
        return real(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    got = _sweep(root, apply=True)
    monkeypatch.undo()
    assert run.exists() and "could not be read" in _whys(got)


@needs_proc
def test_a_pass_that_ran_out_of_time_says_so_and_the_next_goes_on(root, monkeypatch):
    runs = [_run(root, f"old-{n}") for n in range(3)]
    at = [0.0]

    class Clock:
        wall = staticmethod(TR.CLOCK.wall)
        monotonic = staticmethod(lambda: at[0])

    monkeypatch.setattr(SW, "CLOCK", Clock)
    real = SW.remove

    def slow(*a, **k):
        at[0] += 40.0
        return real(*a, **k)

    monkeypatch.setattr(SW, "remove", slow)
    got = _sweep(root, apply=True, limit_s=60.0)
    assert not got.whole and [r.exists() for r in runs] == [False, False, True]
    assert _sweep(root, apply=True, limit_s=60.0).whole and not runs[2].exists()


@needs_proc
def test_a_removal_cut_short_is_finished_by_the_next_pass(root, monkeypatch):
    """What is half removed looks changed a moment ago: under its own name it would stay a day."""
    run = _run(root, "old", mark=None)

    def cut(path: Path) -> None:
        (path / "deep" / "f").unlink()
        raise KeyboardInterrupt

    monkeypatch.setattr(TL.IFS, "rmtree_owned", cut)
    with pytest.raises(KeyboardInterrupt):
        _sweep(root, apply=True)
    monkeypatch.undo()
    assert not run.exists(), "taken out of use in one step, before anything in it goes"
    got = _sweep(root, apply=True, now=TR.CLOCK.wall())
    assert got.removed and not list(root.rglob(f"{SW.GONE}*"))


@needs_proc
def test_a_folder_that_only_begins_like_a_half_removed_one_stays(root):
    _run(root, "old")
    notes = root / "old" / f"{SW.GONE}notes"
    notes.mkdir()
    (notes / "mine").write_text("a lane's own file", encoding="utf-8")
    got = _sweep(root, apply=True)
    assert (notes / "mine").exists() and got.removed == ["old/pytest-of-me/pytest-0"]


@needs_proc
@pytest.mark.parametrize("what", ["runs", "trees", "half removed"])
def test_a_folder_too_wide_to_list_in_time_is_said_not_to_be_looked_through(
    root, monkeypatch, what
):
    """The listing itself is under the limit, not only what is looked through after it."""
    names = {
        "runs": "pytest-of-me/pytest-{}",
        "trees": "ddflow-ci.{}",
        "half removed": SW.GONE + "01234567-89ab-cdef-0123-4567{:08x}",
    }
    made = [root / "wide" / names[what].format(n) for n in range(40)]
    for d in made:
        d.mkdir(parents=True)
    at = [0.0]

    class Clock:
        wall = staticmethod(TR.CLOCK.wall)

        @staticmethod
        def monotonic() -> float:
            at[0] += 1.0
            return at[0]

    monkeypatch.setattr(SW, "CLOCK", Clock)
    for apply in (False, True):
        got = _sweep(root, apply=apply, limit_s=20.0)
        assert not got.whole and not got.removed and "not looked through" in _whys(got)
    assert all(d.is_dir() for d in made)


@needs_proc
def test_the_look_for_owner_markers_is_under_the_limit_too(root, monkeypatch):
    """A run with very many folders was read to its end for them, however late it was."""
    run = _run(root, "old")
    for n in range(40):
        (run / f"test_{n}").mkdir()
    ticks = [0]

    class Clock:
        wall = staticmethod(TR.CLOCK.wall)

        @staticmethod
        def monotonic() -> float:
            ticks[0] += 1
            return float(ticks[0])

    monkeypatch.setattr(SW, "CLOCK", Clock)
    got = _sweep(root, limit_s=20.0)
    assert ticks[0] <= 25 and not got.whole and "not looked through" in _whys(got)


def test_a_process_is_in_a_lane_by_its_folder_or_by_its_command(root, monkeypatch):
    """The second is all there is of one whose working directory nobody may read."""

    def one(pid: int, cwd: str, *argv: str) -> procscan.ProcInfo:
        return procscan.ProcInfo(pid, 1, "python", argv, 7, cwd)

    table = [
        one(1, str(root / "a" / "x"), "python"),
        one(2, "", "python", f"--basetemp={root}/b/pytest-of-me"),
        one(3, "/", "ssh-agent"),
        one(4, "", "ssh-agent"),
        one(5, str(root), "ls", str(root)),
    ]
    monkeypatch.setattr(SW.procscan, "available", lambda: True)
    monkeypatch.setattr(SW.procscan, "snapshot", lambda: table)
    live = SW._worked_in(root)
    assert set(live) == {"a", "b"} and "process 2" in live["b"]


@needs_proc
@pytest.mark.parametrize("slow", ["who lives", "who owns it"])
def test_no_removal_begins_after_the_limit_however_long_the_last_question_took(
    root, monkeypatch, slow
):
    run, at, asked = _run(root, "old"), [0.0], []

    class Clock:
        wall = staticmethod(TR.CLOCK.wall)
        monotonic = staticmethod(lambda: at[0])

    def live() -> dict[str, str]:
        asked.append(1)
        at[0] += 50.0 * (len(asked) > 1 and slow == "who lives")
        return {}

    real = TL.in_use
    if slow == "who owns it":
        monkeypatch.setattr(TL, "in_use", lambda left: at.__setitem__(0, 50.0) or real(left))
    monkeypatch.setattr(SW, "CLOCK", Clock)
    got = _sweep(root, apply=True, live=live, limit_s=20.0)
    assert run.exists() and not got.whole and got.lanes[0].goes == ["pytest-of-me/pytest-0"]


@needs_proc
def test_a_pass_with_no_time_for_any_folder_could_not_run(root):
    _run(root, "old")
    got = _sweep(root, limit_s=-1.0)
    assert "no time to look at any folder" in got.unknown and not got.whole
    assert not _sweep(root.parent / "none", limit_s=-1.0).unknown, (
        "nothing to look at is no failure"
    )


@needs_proc
def test_a_folder_that_cannot_be_read_the_second_time_is_named(root, monkeypatch):
    lane, real, seen = _run(root, "old").parents[1], Path.iterdir, []

    def iterdir(self: Path):
        if self == lane:
            seen.append(1)
            if len(seen) > 1:
                raise PermissionError(13, "no")
        return real(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    assert TL.list_lane(lane, RULE).unreadable == ["old"]


@needs_proc
@pytest.mark.parametrize("which", ["the run", "a folder deep in it"])
def test_an_unmarked_run_that_cannot_be_read_stays(root, monkeypatch, which):
    """Its marker, or what changed in it lately, may be in what nobody could read."""
    run, real = _run(root, "old", mark=None), Path.iterdir
    shut = run if which == "the run" else run / "deep"

    def iterdir(self: Path):
        if self == shut:
            raise PermissionError(13, "no")
        return real(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    got = _sweep(root, apply=True)
    monkeypatch.undo()
    assert run.exists() and not got.removed and "could not be read" in _whys(got)


@needs_proc
def test_a_size_that_cannot_be_read_is_not_put_down_to_the_time(root, monkeypatch):
    _run(root, "old")

    def unreadable(*_a) -> int:
        raise PermissionError(13, "no")

    monkeypatch.setattr(TL, "look", unreadable)
    got = _sweep(root)
    assert got.whole and got.lanes[0].goes and not got.lanes[0].measured


class _Ticks:
    """A clock that a second passes on each time it is looked at."""

    wall = staticmethod(TR.CLOCK.wall)

    def __init__(self) -> None:
        self.at = 0.0

    def monotonic(self) -> float:
        self.at += 1.0
        return self.at


@needs_proc
def test_the_list_of_the_lanes_is_under_the_limit_too(root, monkeypatch):
    for n in range(40):
        (root / f"lane-{n}").mkdir()
    clock = _Ticks()
    monkeypatch.setattr(SW, "CLOCK", clock)
    got = _sweep(root, limit_s=20.0)
    assert "no time to look at any folder" in got.unknown and not got.whole
    assert clock.at <= 25


@needs_proc
def test_asking_each_name_whether_it_is_a_folder_is_under_the_limit_too(root, monkeypatch):
    """The names come at once, what they are does not: on a slow disk that is most of the time."""
    for n in range(40):
        (root / f"lane-{n}").mkdir()
    clock, real, asked = _Ticks(), SW.is_folder, []

    def slow(d: Path) -> bool:
        asked.append(d)
        clock.at += 10.0
        return real(d)

    monkeypatch.setattr(SW, "CLOCK", clock)
    monkeypatch.setattr(SW, "is_folder", slow)
    got = _sweep(root, limit_s=80.0)
    assert len(asked) < 10 and not got.whole


@needs_proc
def test_a_shared_folder_there_was_no_time_to_list_is_said(root, monkeypatch):
    _run(root, "a")
    for n in range(40):
        (root / "cache" / f"x{n}").mkdir(parents=True)
    monkeypatch.setattr(SW, "CLOCK", _Ticks())
    got = _sweep(root, limit_s=30.0)
    assert [x.lane for x in got.lanes if x.kept] == ["cache"] and not got.whole


@needs_proc
def test_what_could_not_be_removed_is_left_for_the_next_pass(root, monkeypatch):
    """Under the name it has by then: the one it had is no longer there."""
    run = _run(root, "old")
    monkeypatch.setattr(TL.IFS, "rmtree_owned", lambda *_a, **_k: None)
    got = _sweep(root, apply=True)
    [name] = got.lanes[0].goes
    assert not run.exists() and (root / "old" / name / "deep" / "f").exists()
    assert name.startswith(SW.GONE) and TL.NOT_REMOVED in _whys(got) and not got.removed
    monkeypatch.undo()
    assert _sweep(root, apply=True).removed == [f"old/{name}"]


@needs_proc
def test_what_there_is_no_time_to_look_through_is_said_to_be_unmeasured(root, monkeypatch):
    known, unknown = _run(root, "b-marked"), _run(root, "a-unmarked", mark=None)
    asked = [0.0]

    class Clock:
        """Time for the listings, none for what is looked through after them."""

        wall = staticmethod(TR.CLOCK.wall)
        monotonic = staticmethod(lambda: asked[0])

    monkeypatch.setattr(SW, "CLOCK", Clock)
    real = TL.look
    monkeypatch.setattr(TL, "look", lambda *a: asked.__setitem__(0, 99.0) or real(*a))
    got = _sweep(root)
    by = {lane.lane: lane for lane in got.lanes}
    assert by["b-marked"].goes and not by["b-marked"].measured
    assert not by["a-unmarked"].goes and "not looked through" in _whys(got)
    assert known.exists() and unknown.exists() and not got.whole


@needs_proc
def test_an_owner_file_that_cannot_go_does_not_end_the_pass(root):
    tree, run = root / "a" / "ddflow-ci.x", _run(root, "b")
    tree.mkdir(parents=True)
    marker = tree.with_name("owner")
    marker.mkdir()  # not a file: it cannot be unlinked
    rule = TR.ScratchRule("ddflow-ci.", lambda _d: marker, lambda _d: False)
    got = _sweep(root, apply=True, rule=rule)
    assert not tree.exists() and not run.exists() and marker.exists()
    assert got.removed == ["a/ddflow-ci.x", "b/pytest-of-me/pytest-0"]


@pytest.mark.parametrize("line", ["[]", "null", "torn {", b"\xff\xfe"])
def test_a_log_nobody_can_read_means_nobody_can_tell(tmp_path, line):
    shard = tmp_path / "someone.jsonl"
    shard.write_bytes(line if isinstance(line, bytes) else line.encode())
    with pytest.raises(SW.CannotTell, match="someone"):
        SW._wrote_since([shard], 0.0)


# -- the project ------------------------------------------------------------------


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


@needs_proc
@pytest.mark.parametrize("which", ["lane", "base"])
def test_a_folder_that_may_be_listed_but_not_entered_is_named(root, which):
    """Its names can be read and nothing can be asked about them: `is_dir` then says no."""
    base = _run(root, "old").parent
    shut = base if which == "base" else base.parent
    shut.chmod(0o444)
    try:
        try:
            next(shut.iterdir()).lstat()
        except PermissionError:
            got = _sweep(root, apply=True)
        else:
            pytest.skip("this user may enter every folder")
    finally:
        shut.chmod(0o755)
    assert "could not be read" in _whys(got) and not got.removed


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
def test_a_pass_that_could_no_longer_tell_is_no_success_either(root):
    runs = [_run(root, f"old-{n}") for n in range(2)]
    asked: list[int] = []

    def live() -> dict[str, str]:
        asked.append(1)
        if len(asked) > 2:
            raise SW.CannotTell("the lane records cannot be read")
        return {}

    got = _sweep(root, apply=True, live=live)
    assert [r.exists() for r in runs] == [False, True]
    assert "the lane records cannot be read" in got.unknown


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
