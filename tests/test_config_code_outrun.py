"""A merge that brings a knob and its value while a process runs: the process keeps the code it loaded, and
meets the new knob in the config file of its own tree. It is newer than the process, no typo
(B-merge-new-knob-valueerror, B4641584714: the merge gate went unrecorded, a gate run lost its outcome)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import ddflow
from ddflow.config import _tree as TREE

PACKAGE = Path(ddflow.__file__).resolve().parent
LEASE = "ddflow/config_sections/lease.py"

#: Loads the config, waits for the "merge", loads it again in the same process.
PROCESS = """
import sys
from pathlib import Path
from ddflow.config import Config
root = Path(sys.argv[1])
Config.load(root)
print("loaded", flush=True)
sys.stdin.readline()
cfg = Config.load(root)
print(cfg.lease.ttl_s, cfg.unknown_knobs)
"""


@pytest.fixture(scope="module")
def package(tmp_path_factory) -> Path:
    """A tree of its own holding the code: what a merge changes under a running process."""
    tree = tmp_path_factory.mktemp("outrun") / "tree"
    skip = shutil.ignore_patterns("__pycache__", "upgrade", "surfaces", "harnesses")
    shutil.copytree(PACKAGE, tree / "ddflow", ignore=skip)
    (tree / ".ddflow").mkdir()
    return tree


def _config(tree: Path, text: str) -> None:
    (tree / ".ddflow" / "config.toml").write_text(text, encoding="utf-8")


def _start(tree: Path) -> subprocess.Popen:
    _config(tree, "[lease]\nttl_s = 77\n")
    p = subprocess.Popen(
        [sys.executable, "-c", PROCESS, str(tree)], cwd=tree, text=True, env={"PYTHONPATH": str(tree)},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )  # fmt: skip
    assert p.stdout is not None and p.stdout.readline() == "loaded\n", p.communicate()
    return p


@pytest.mark.timeout(120)  # a child that hangs before its first line fails here
def test_a_process_survives_the_merge_of_a_new_knob(package):
    p = _start(package)
    with (package / LEASE).open("a", encoding="utf-8") as fh:
        fh.write("\n# the merged code, which declares the new knob\n")
    _config(package, "[lease]\nttl_s = 78\nfrom_the_merge = true\n")
    out, err = p.communicate("\n", timeout=60)
    assert p.returncode == 0, err
    assert out == "78 ['lease.from_the_merge']\n"
    assert "lease.from_the_merge" in err and "started before" in err, "it says what it skipped"


@pytest.mark.timeout(120)
def test_an_edit_that_keeps_size_and_modification_time_is_seen(package, monkeypatch):
    monkeypatch.setattr(TREE, "_CODE_TREE", package)
    monkeypatch.setattr(TREE, "_LOADED", TREE._stamp(package))
    assert not TREE.outrun()
    at, was = package / LEASE, (package / LEASE).stat()
    at.write_bytes(at.read_bytes().replace(b"lease", b"LEASE", 1))
    os.utime(at, ns=(was.st_atime_ns, was.st_mtime_ns))
    now = at.stat()
    assert (now.st_mtime_ns, now.st_size) == (was.st_mtime_ns, was.st_size) and TREE.outrun()


@pytest.mark.timeout(120)
def test_a_typo_is_refused_while_the_code_is_what_it_was(package):
    p = _start(package)
    _config(package, "[lease]\nttl_s = 78\nttl_secs = 1\n")
    _out, err = p.communicate("\n", timeout=60)
    assert p.returncode != 0 and "unknown knob 'lease.ttl_secs'" in err


def test_every_reader_that_asks_is_watched():
    """`_is_code_tree` decides for these readers too: what each one knows is its own source."""
    asks = [
        f.relative_to(PACKAGE).as_posix()
        for f in (PACKAGE / "services").rglob("*.py")
        if "_is_code_tree(" in f.read_text(encoding="utf-8")
    ]
    unwatched = [a for a in asks if a not in TREE._READERS]
    assert asks and unwatched == ["services/configcompat.py"], "it only reports"
