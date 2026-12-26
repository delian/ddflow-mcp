"""A write killed part-way leaves its temporary file behind; ddflow collects its own ones, and
only those no process has open (bug B-IDX-temp-leftovers).

Four such files, one of 195 MB, sat in `.ddflow/local` for twelve days: the snapshot cleanup
matched finished snapshot names only. Deleting by age alone would be wrong the other way: a
writer that is merely stopped still holds its file, so the kernel is asked, not the clock.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.adapters import fsio
from ddflow.config import LogConfig
from ddflow.infra.log import EventLog, _dead_temps
from ddflow.services import leaseclock, shardmarks

ROOT = Path(__file__).resolve().parents[1]
DAY = 86400.0
STALE = (LogConfig().snapshot_stale_days + 1) * DAY

#: Without leases nothing is removed, by design; what must be KEPT is tested everywhere.
removes = pytest.mark.skipif(
    not hasattr(fsio.fcntl, "F_SETLEASE"), reason="this platform has no file leases (Linux only)"
)

#: Starts an atomic write of argv[1] and either dies in the middle of it or waits, file open,
#: for a line on stdin and then finishes.
WRITER = """
import os, sys
from ddflow.adapters import fsio
with fsio.atomic_file(sys.argv[1], fsync=False) as fh:
    fh.write(b"half")
    fh.flush()
    if sys.argv[2] == "die":
        os._exit(9)
    print("open", flush=True)
    sys.stdin.readline()
"""


@pytest.fixture
def log(repo) -> EventLog:
    out = EventLog(repo, "agent-test")
    out.append("task.added", "T1", {"title": "one"})
    out._snapshot_path().parent.mkdir(parents=True, exist_ok=True)
    return out


def _writer(target: Path, how: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", WRITER, str(target), how],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )


def _temps(directory: Path) -> list[Path]:
    return sorted(directory.glob(".*.tmp"))


def _age(path: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then))


def _killed_write(target: Path) -> Path:
    before = set(_temps(target.parent))
    with _writer(target, "die") as p:
        p.communicate(timeout=120)
    (left,) = set(_temps(target.parent)) - before
    return left


def _sweep(log: EventLog) -> None:
    """What every snapshot write ends with."""
    mine = log._snapshot_path()
    mine.write_bytes(b"x")
    log._collect_stale_snapshots(mine)


@removes
def test_the_temp_file_of_a_killed_snapshot_write_is_collected(log):
    left = _killed_write(log._snapshot_path())
    _sweep(log)
    assert left.exists(), "too young: the age is [log].snapshot_stale_days"
    _age(left, STALE)
    _sweep(log)
    assert not left.exists()


@removes
@pytest.mark.parametrize("name", [shardmarks.NAME, leaseclock.LIVE, leaseclock.LEDGER])
def test_the_temp_file_of_a_local_document_is_collected_too(log, name):
    left = _killed_write(log._snapshot_path().with_name(name))
    _age(left, STALE)
    _sweep(log)
    assert not left.exists()


def test_a_file_another_process_is_still_writing_is_never_removed(log):
    """However old it looks: the writer may be stopped, not dead. It then publishes as usual."""
    target = log._snapshot_path().with_name(shardmarks.NAME)
    with _writer(target, "wait") as p:
        assert p.stdout.readline() == "open\n"
        (temp,) = _temps(target.parent)
        _age(temp, STALE)
        _sweep(log)
        assert temp.exists()
        p.communicate("go\n", timeout=120)
    assert p.returncode == 0 and target.read_bytes() == b"half"


@pytest.mark.parametrize(
    "name",
    [
        "notes.tmp",
        ".notes.0123456789ab.tmp",  # the shape is ours, the name is not one we write here
        ".shard-marks.tmp",
        ".shard-marks.0123456789AB.tmp",
        ".shard-marks.0123456789ab.tmp.bak",
        "shard-marks",
        ".shard-marks.lock",
    ],
)
def test_a_file_that_is_not_provably_ours_is_left_alone(log, name):
    f = log._snapshot_path().with_name(name)
    f.write_bytes(b"x")
    _age(f, 400 * DAY)
    _sweep(log)
    assert f.exists()


def test_a_link_with_our_name_is_not_followed_or_removed(log, tmp_path):
    precious = tmp_path / "precious"
    precious.write_bytes(b"x")
    _age(precious, 400 * DAY)
    link = log._snapshot_path().with_name(".shard-marks.0123456789ab.tmp")
    link.symlink_to(precious)
    then = time.time() - 400 * DAY
    os.utime(link, (then, then), follow_symlinks=False)
    _sweep(log)
    assert precious.read_bytes() == b"x" and link.is_symlink()


@removes
def test_the_sweep_also_runs_with_snapshots_turned_off(repo):
    """`[log].snapshot = false` never writes a snapshot, so it never came to the cleanup. Each
    process sweeps once, so the next command collects what an earlier one left."""
    run_cli(repo, "init")
    run_cli(repo, "config", "log.snapshot", "false")
    log = EventLog(repo, "agent-test")
    left = _killed_write(log._snapshot_path())
    _age(left, STALE)
    command = [sys.executable, "-m", "ddflow", "--repo", str(repo), "status"]
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    subprocess.run(command, check=True, capture_output=True, env=env, timeout=120)
    assert not left.exists()


@removes
@pytest.mark.parametrize(("setting", "days"), [(0, 7), (7, 7), (30, 30)])
def test_a_file_must_be_seven_days_old_or_more_if_the_setting_says_so(repo, setting, days):
    """The operator approved "older than 7 days" (Qd37f301c7a): no setting makes it less."""
    log = EventLog(repo, "agent-test", log_cfg=LogConfig(snapshot_stale_days=setting))
    log._snapshot_path().parent.mkdir(parents=True, exist_ok=True)
    left = _killed_write(log._snapshot_path())
    _age(left, days * DAY - 60)
    _sweep(log)
    assert left.exists()
    _age(left, days * DAY + 60)
    _sweep(log)
    assert not left.exists()


def test_the_four_names_are_the_ones_the_operator_approved():
    """A fifth needs a new answer first; then change this list together with the question id."""
    names = re.search(r"\\\.\((.*)\)\\\.\[0-9a-f\]\{12\}", _dead_temps._LOCAL_TEMP.pattern).group(1)
    assert names == r"read-snapshot(-[0-9a-f]{16})?\.bin|shard-marks|lease-live|lease-seen"


def _write(how: str, target: Path, text: str) -> None:
    if how == "atomic_write":
        fsio.atomic_write(target, text)
    else:
        with fsio.atomic_file(target) as fh:
            fh.write(text.encode())


@pytest.mark.parametrize("write", ["atomic_write", "atomic_file"])
def test_a_write_error_that_only_close_reports_publishes_nothing(tmp_path, monkeypatch, write):
    """A network filesystem says so at close: the old file must still be there."""
    target = tmp_path / "doc"
    target.write_text("old")
    real = os.fdopen

    def fdopen(fd, *args):
        fh = real(fd, *args)
        close = fh.close

        class Late:
            def __enter__(self):
                return fh

            def __exit__(self, *exc):
                close()
                raise OSError(122, "Disk quota exceeded")

        return Late()

    monkeypatch.setattr(fsio.os, "fdopen", fdopen)
    with pytest.raises(OSError, match="quota"):
        _write(write, target, "new")
    assert target.read_text() == "old" and os.listdir(tmp_path) == ["doc"]


@pytest.mark.parametrize("write", ["atomic_write", "atomic_file"])
def test_no_descriptor_is_left_open(tmp_path, write):
    if not Path("/proc/self/fd").is_dir():
        pytest.skip("no /proc on this platform")
    with (tmp_path / "seen").open("wb"):
        assert _open_below(tmp_path) == [str(tmp_path / "seen")], "it sees an open file"
    for n in range(20):
        _write(write, tmp_path / "doc", str(n))
    assert _open_below(tmp_path) == []


def _open_below(folder: Path) -> list[str]:
    """What this process has open below ``folder``: other threads' files do not count."""
    out = []
    for fd in Path("/proc/self/fd").iterdir():
        with contextlib.suppress(OSError):  # closed since it was listed
            out.append(str(fd.readlink()))
    return [f for f in out if f.startswith(f"{folder}/")]


@pytest.mark.parametrize("write", ["atomic_write", "atomic_file"])
def test_a_writer_has_its_file_open_until_it_has_its_name(tmp_path, monkeypatch, write):
    """Or a writer stopped between closing and renaming would look dead."""
    target, seen = tmp_path / "doc", []
    real = os.replace

    def replace(src, dst):
        seen.append(fsio.unlink_unopened(Path(src)))
        real(src, dst)

    monkeypatch.setattr(fsio.os, "replace", replace)
    _write(write, target, "whole")
    assert seen == [False] and target.read_bytes() == b"whole"


def test_where_the_kernel_cannot_tell_the_file_stays(tmp_path, monkeypatch):
    f = tmp_path / "f"
    f.write_bytes(b"x")
    monkeypatch.delattr(fsio.fcntl, "F_SETLEASE", raising=False)
    assert fsio.unlink_unopened(f) is False and f.exists()


@removes
def test_an_open_file_in_this_very_process_counts_as_open(tmp_path):
    f = tmp_path / "f"
    f.write_bytes(b"x")
    with f.open("rb"):
        assert fsio.unlink_unopened(f) is False and f.exists()
    assert fsio.unlink_unopened(f) is True and not f.exists()
    assert fsio.unlink_unopened(f) is False, "already gone"
