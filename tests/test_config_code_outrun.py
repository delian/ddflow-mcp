"""A merge that brings a knob and its value while a process runs: the process keeps the code it loaded, and
meets the new knob in the config file of its own tree. It is newer than the process, no typo
(B-merge-new-knob-valueerror, B4641584714: the merge gate went unrecorded, a gate run lost its outcome)."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

import ddflow
from ddflow.adapters import proc
from ddflow.adapters.fs import DEFAULT as FS
from ddflow.config_sections import _loaded as TREE

PACKAGE = Path(ddflow.__file__).resolve().parent

#: One process: loads the config, has the files changed under it, loads the config again. Its
#: arguments are the tree, the text the merge adds to the code ("" for none) and the merged config.
PROCESS = """
import sys
from pathlib import Path
from ddflow.config import Config
root, code, config = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
Config.load(root)
lease = root / "ddflow/config_sections/lease.py"
if code:
    lease.write_text(lease.read_text() + code)
(root / ".ddflow/config.toml").write_text(config)
cfg = Config.load(root)
print(cfg.lease.ttl_s, cfg.unknown_knobs)
"""


@pytest.fixture
def tree(tmp_path) -> Path:
    """A tree of its own holding the config code: what a merge changes under a running process."""
    root = tmp_path / "tree"
    for name in ("adapters", "config", "config_sections", "core", "templates"):
        FS.copy_tree(PACKAGE / name, root / "ddflow" / name)
    FS.copy_file(PACKAGE / "__init__.py", root / "ddflow" / "__init__.py")
    (root / ".ddflow").mkdir()
    (root / ".ddflow" / "config.toml").write_text("[lease]\nttl_s = 77\n", encoding="utf-8")
    return root


def _merged(tree: Path, code: str, config: str) -> proc.Captured:
    argv = [sys.executable, "-c", PROCESS, str(tree), code, config]
    return proc.capture(argv, timeout=120, cwd=tree, env={"PYTHONPATH": str(tree)}).unwrap()


def test_a_process_survives_the_merge_of_a_new_knob(tree):
    code = "\n# the merged code, which declares the new knob\n"
    got = _merged(tree, code, "[lease]\nttl_s = 78\nfrom_the_merge = true\n")
    assert got.returncode == 0, got.stderr
    assert got.stdout == "78 ['lease.from_the_merge']\n"
    assert "lease.from_the_merge" in got.stderr and "started before" in got.stderr, "it says so"


def test_a_typo_is_refused_while_the_code_is_what_it_was(tree):
    got = _merged(tree, "", "[lease]\nttl_s = 78\nttl_secs = 1\n")
    assert got.returncode != 0 and "unknown knob 'lease.ttl_secs'" in got.stderr


def test_the_code_is_stamped_before_any_section_is_imported(tree):
    """A merge that ends while the sections are being imported is seen, too, whoever imports them."""
    say = "import sys, ddflow.config_sections as S; print(*[n for n in sys.modules if n.startswith(S.__name__ + '.')])"
    argv, env = [sys.executable, "-c", say], {"PYTHONPATH": str(tree)}
    got = proc.capture(argv, timeout=120, cwd=tree, env=env).unwrap()
    assert got.stdout.split()[:1] == ["ddflow.config_sections._loaded"], got.stderr


class _Files:
    """A tree in which each file reads as ``stat``: no disk, so any pair of times can be told."""

    suffix = ".py"

    def __init__(self, **stat: int) -> None:
        self._stat = NS(**stat)

    def __truediv__(self, _name: str) -> _Files:
        return self

    def stat(self) -> NS:
        return self._stat

    def __str__(self) -> str:
        return "a.py"


@pytest.mark.parametrize("field", ["st_mtime_ns", "st_ctime_ns", "st_size"])
def test_one_changed_time_or_size_is_enough(field):
    """The change time alone too: a copy may set the modification time back and keep the size."""
    was = {"st_mtime_ns": 1, "st_ctime_ns": 1, "st_size": 1}
    assert TREE._stamp(_Files(**was)) == TREE._stamp(_Files(**was))
    assert TREE._stamp(_Files(**was)) != TREE._stamp(_Files(**{**was, field: 2}))


def test_every_reader_that_asks_is_watched():
    """`_is_code_tree` decides for these readers too: what each one knows is its own source."""
    asks = [
        f.relative_to(PACKAGE).as_posix()
        for f in (PACKAGE / "services").rglob("*.py")
        if "_is_code_tree(" in f.read_text(encoding="utf-8")
    ]
    unwatched = [a for a in asks if a not in TREE._READERS]
    assert asks and unwatched == ["services/configcompat.py"], "it only reports"
