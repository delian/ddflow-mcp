"""The `PyCompiler` port: one set of cases against the default adapter and the shipped fake.

`CONFORMANCE` is read by the generic contract test (tests/test_ports_contract.py).
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from ddflow.adapters.fakes.pycompile import FakePyCompiler


def pycompile_cases(c) -> None:
    with tempfile.TemporaryDirectory() as d:
        _cases(c, Path(d))


def _cases(c, tmp: Path) -> None:
    (tmp / "m.py").write_text("X = 1\n")
    env = {"PYTHONPYCACHEPREFIX": str(tmp / "prefix"), "PATH": ""}
    got = c.warm(sys.executable, cwd=tmp, env=env, modules=("m", "no_such_mod"), timeout_s=120)
    assert got.compiled >= 1 and got.failed == 0 and not got.error
    assert got.missing == ("no_such_mod",)
    # No private prefix: nothing may be written beside the sources.
    bare = c.warm(sys.executable, cwd=tmp, env={"PATH": ""}, modules=("m",), timeout_s=120)
    assert bare.error and not bare.compiled
    gone = c.warm(str(tmp / "no-python"), cwd=tmp, env=env, modules=("m",), timeout_s=120)
    assert gone.error and not gone.compiled


def _real(monkeypatch):
    from ddflow.adapters.pycompile import DEFAULT

    return DEFAULT


CONFORMANCE = {"PyCompiler": {"real": _real, "cases": pycompile_cases}}


def test_the_default_adapter_passes_the_pycompile_cases(tmp_path, monkeypatch):
    _cases(_real(monkeypatch), tmp_path)
    assert list((tmp_path / "prefix").rglob("m.*.pyc")) and not list(
        tmp_path.glob("**/__pycache__")
    )


def test_the_fake_passes_the_pycompile_cases():
    pycompile_cases(FakePyCompiler())
