"""The launch-log drain (`adapters.proc_log`) keeps its bound and reaches the OS by the port."""

from __future__ import annotations

import ast
import io
from pathlib import Path

from ddflow.adapters import proc_log


def test_the_drain_keeps_the_log_within_its_limit(tmp_path):
    log = tmp_path / "launch.log"
    log.touch()
    with log.open("ab") as target:
        proc_log._drain(io.BytesIO(b"0123456789" * 100), target, 16, log)
    assert log.read_bytes() == b"0123456789012345"


def test_the_drain_reads_the_size_through_the_fsio_port(tmp_path, monkeypatch):
    log = tmp_path / "launch.log"
    log.touch()
    asked = []
    monkeypatch.setattr(proc_log.fsio, "fd_size", lambda fd: asked.append(fd) or 12)
    with log.open("ab") as target:
        proc_log._drain(io.BytesIO(b"0123456789"), target, 16, log)
        assert asked == [target.fileno()]
    assert log.read_bytes() == b"0123", "the port's size must set the remaining capacity"


def test_the_drain_module_does_not_import_os():
    """`os` here is a new importer outside its declared home (test_arch_deps, clock-env)."""
    tree = ast.parse(Path(proc_log.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {name.name.partition(".")[0] for name in node.names}
        elif isinstance(node, ast.ImportFrom) and not node.level:
            imported.add((node.module or "").partition(".")[0])
    assert "os" not in imported
