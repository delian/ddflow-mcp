"""One pass over the shard files per read command: `brief` and `status` read the log from
several places (load, projection, health, progress, contests), and each used to re-read
every shard. Counted in shard reads, never in wall-clock."""

from __future__ import annotations

import contextlib
import io
import subprocess
from pathlib import Path

import pytest

from ddflow.infra.log import EventLog
from ddflow.infra.log import _read as R
from ddflow.services import logfixture
from ddflow.surfaces.cli import main


@pytest.fixture
def project(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    logfixture.generate(tmp_path / ".ddflow" / "events", 1500, seed=5)
    return tmp_path


def _run(repo: Path, *argv: str) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
        main(["--repo", str(repo), "--agent", "tester", *argv])
    return out.getvalue()


def _shard_reads(monkeypatch, repo: Path, *argv: str) -> int:
    n = {"reads": 0}
    real = R._ReadMixin._read_delta

    def counting(self, *a, **k):
        n["reads"] += 1
        return real(self, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(R._ReadMixin, "_read_delta", counting)
        _run(repo, *argv)
    return n["reads"]


@pytest.mark.parametrize("cmd", [("brief",), ("status",), ("status", "--full")])
def test_a_read_command_reads_each_shard_once(project, monkeypatch, cmd):
    _run(project, *cmd)  # warm: a first run builds the index and the snapshot
    shards = len(list((project / ".ddflow" / "events").glob("*.jsonl")))
    assert shards
    assert _shard_reads(monkeypatch, project, *cmd) <= shards


def test_the_memo_sees_an_append_made_inside_the_scope(project):
    log = EventLog(project, "tester")
    other = EventLog(project, "someone-else")
    with R.read_memo():
        before = len(log.read_all())
        assert len(log.read_all()) == before  # served from the memo
        other.append("task.added", "TNEW", {"title": "t"})  # a different shard grows
        assert len(log.read_all()) > before
        log.append("task.added", "TNEW2", {"title": "t"})
        assert len(log.read_all()) > before + 1


def test_outside_a_scope_nothing_is_memoised(project):
    log = EventLog(project, "tester")
    before = len(log.read_all())
    EventLog(project, "someone-else").append("task.added", "TNEW", {"title": "t"})
    assert len(log.read_all()) > before


def test_the_parse_cache_total_follows_its_entries():
    from ddflow.infra.log import _parse as P

    c = P._ParseCache()
    a = P._Parsed(0, "d", [object()] * 3, 0, gen=object())
    c[Path("a")] = a
    assert c.total == 3
    a.events.extend([object()] * 2)
    c[Path("a")] = a
    assert c.total == 5
    c.pop(Path("a"))
    assert c.total == 0
    c[Path("b")] = a
    c.clear()
    assert c.total == 0 and not c
