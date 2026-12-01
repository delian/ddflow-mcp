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


def test_the_drain_reads_the_size_through_the_fsio_port():
    """`os` here put a new importer outside its declared home (test_arch_deps, clock-env)."""
    tree = ast.parse(Path(proc_log.__file__).read_text(encoding="utf-8"))
    imported = {
        name.name for node in ast.walk(tree) if isinstance(node, ast.Import) for name in node.names
    }
    assert "os" not in imported
