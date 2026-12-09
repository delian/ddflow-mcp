"""The `ProcTable` port: the default adapter's behaviour and the fake's (CONFORMANCE)."""

from __future__ import annotations

import tempfile
from pathlib import Path

from ddflow.adapters import procscan as P
from ddflow.adapters.fakes import FAKES
from ddflow.adapters.fakes.procscan import FakeProcTable
from ddflow.adapters.procscan import ProcInfo, ProcTable


def _tree() -> str:
    root = Path(tempfile.mkdtemp()) / "proc"
    d = root / "100"
    d.mkdir(parents=True)
    (d / "stat").write_text("100 (kilo) S 1 0 0\n")
    (d / "cmdline").write_bytes(b"kilo\0run\0")
    (d / "status").write_text("Uid:\t1000\t1000\t1000\t1000\n")
    (d / "cwd").symlink_to("/work")
    (root / "self").symlink_to(d)
    return str(root)


def proc_table_conformance(t: ProcTable) -> None:
    assert isinstance(t.available(), bool) and isinstance(t.own_uid(), int)
    snap = t.snapshot()
    pids = [p.pid for p in snap]
    assert pids == sorted(set(pids))
    assert all(isinstance(p, ProcInfo) and isinstance(p.argv, tuple) for p in snap)
    if not t.available():
        assert snap == []


CONFORMANCE = {
    "ProcTable": {
        "real": lambda monkeypatch: P.SystemProcTable(_tree()),
        "fake": lambda monkeypatch: FakeProcTable([ProcInfo(100, 1, "kilo", ("kilo",), 1000)]),
        "cases": proc_table_conformance,
    }
}


def test_the_adapter_and_the_fake_satisfy_the_port():
    assert isinstance(P.SystemProcTable(_tree()), ProcTable) and isinstance(
        FakeProcTable(), ProcTable
    )
    assert FAKES["ProcTable"] is FakeProcTable


def test_the_real_adapter_reads_the_tree():
    t = P.SystemProcTable(_tree())
    (p,) = t.snapshot()
    assert (p.pid, p.ppid, p.comm, p.argv, p.uid, p.cwd) == (
        100,
        1,
        "kilo",
        ("kilo", "run"),
        1000,
        "/work",
    )
    assert t.own_uid() == 1000 and t.available()


def test_no_table_is_unavailable_and_empty():
    t = P.SystemProcTable("/nonexistent-proc-root")
    assert not t.available() and t.snapshot() == []
    f = FakeProcTable([ProcInfo(1, 0, "init", ("init",), 0)], available=False)
    assert not f.available() and f.snapshot() == []
