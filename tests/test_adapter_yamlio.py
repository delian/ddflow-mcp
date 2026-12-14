"""The `YamlIo` port: one set of cases against `YamlLibIo` and the shipped `FakeYamlIo`, plus
the real adapter's own promises (one error family, PyYAML imported only when used).

`CONFORMANCE` is read by the generic contract test (tests/test_ports_contract.py).
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from ddflow.adapters.fakes.yamlio import FakeYamlIo
from ddflow.adapters.yamlio import DEFAULT, YamlError, YamlIo, YamlLibIo

ALWAYS = True  # scans the source as text: no import closure reaches it (Bc2e84ec92f)

DATA = {
    "mcp_servers": {
        "ddflow": {"command": "/x/ddflow-mcp", "args": ["--agent=l", "/w"], "env": {"A": "b"}}
    },
    "n": 3,
    "flag": True,
}


def yaml_cases(io) -> None:
    assert isinstance(io, YamlIo)
    text = io.dumps(DATA)
    assert isinstance(text, str) and text.endswith("\n")
    assert io.loads(text) == DATA  # what is written reads back
    assert io.loads("") is None  # an empty document is nothing, not an error
    assert io.loads('{"a": [1, 2]}') == {"a": [1, 2]}  # flow style (and so JSON) is YAML
    with pytest.raises(YamlError):
        io.loads("{a: [1,")
    with pytest.raises(YamlError):
        io.dumps({"k": object()})  # a value YAML has no form for: the one error family


CONFORMANCE = {"YamlIo": {"real": lambda monkeypatch: YamlLibIo(), "cases": yaml_cases}}


def test_the_default_adapter_passes_the_yaml_cases():
    yaml_cases(YamlLibIo())


def test_the_fake_passes_the_yaml_cases():
    yaml_cases(FakeYamlIo())


def test_the_default_yaml_io_is_looked_up_in_the_family_not_imported():
    assert isinstance(DEFAULT, YamlIo) and not isinstance(DEFAULT, FakeYamlIo)


def test_the_real_adapter_writes_block_style_in_the_order_given_and_never_executes_tags():
    text = YamlLibIo().dumps({"b": {"c": [1]}, "a": "x"})
    assert (
        text == "b:\n  c:\n  - 1\na: x\n"
    )  # insertion order, not sorted: the file reads as written
    with pytest.raises(YamlError):
        YamlLibIo().loads("!!python/object/apply:os.system ['true']")  # safe_load refuses a tag


def test_a_tuple_is_written_as_a_list():
    assert YamlLibIo().loads(YamlLibIo().dumps({"args": ("a", "b")})) == {"args": ["a", "b"]}


def test_importing_the_adapter_does_not_import_pyyaml():
    code = "import sys, ddflow.adapters.yamlio; print('yaml' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "False"  # hot commands must not load it (test_import_hygiene)


def test_no_other_module_imports_pyyaml():
    """`yaml` has ONE home. The adapter loads it with `importlib` (so importing ddflow never
    loads it), which the architecture census cannot see: this is the guard for that family."""
    root = Path(__file__).resolve().parents[1] / "ddflow"
    home = root / "adapters" / "yamlio.py"
    offenders = []
    for path in root.rglob("*.py"):
        if path == home:
            continue
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom) and not node.level
                else []
            )
            if any(n.split(".")[0] == "yaml" for n in names):
                offenders.append(f"{path.relative_to(root.parent)}:{node.lineno}")
    assert not offenders, f"import yaml only in ddflow/adapters/yamlio.py (YamlIo): {offenders}"
