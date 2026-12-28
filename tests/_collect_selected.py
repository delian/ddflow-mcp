"""Many test files named on the command line are collected by ONE walk of their folders
(TS-collect-selected).

pytest reads the folder of a named file anew for every name, so that a file named twice runs twice
(`Session.collect`): 448 names meant 448 walks of 2,250 files, 83 CPU seconds in every xdist worker,
and one walk takes 7. So when all the arguments are plain test files, this plugin asks pytest for the
folder above them and keeps the named files alone. The command line, and all that ddflow makes of it
(its class, its cache key, its evidence), stays as it is.

What is collected is what the names give: the same node ids in the same order. Arguments that this
cannot promise for (a node id, a folder, a name twice, a file pytest would not take by its pattern, a
run that puts failed tests first) are left to pytest. A named file that the walk did not come to ends
the run: nothing is dropped unsaid.
"""

from __future__ import annotations

import os
from collections.abc import Generator
from fnmatch import fnmatch
from pathlib import Path
from typing import NamedTuple

import pytest


class _Selection(NamedTuple):
    top: Path  #: the folder to walk
    order: dict[Path, int]  #: the named files, by their place on the command line
    folders: frozenset[Path]  #: every folder on the way to one
    seen: set[Path]  #: the named files that were collected


_SELECTION = pytest.StashKey[_Selection]()
#: Options under which the order of collection is not that of the command line, or a name is no file.
_OWN_ORDER = ("lf", "failedfirst", "newfirst", "stepwise", "pyargs", "keepduplicates")


def _selection(config: pytest.Config) -> _Selection | None:
    """The files the command line names, when they are all it names; else None."""
    if len(config.args) < 2 or any(config.getoption(name, False) for name in _OWN_ORDER):
        return None
    patterns = config.getini("python_files")
    files = [Path(os.path.abspath(config.invocation_params.dir / arg)) for arg in config.args]
    plain = all(f.is_file() and any(fnmatch(f.name, p) for p in patterns) for f in files)
    if not plain or len(set(files)) < len(files):
        return None
    top = Path(os.path.commonpath([f.parent for f in files]))
    if not top.is_relative_to(config.rootpath):
        return None
    folders = frozenset(p for f in files for p in f.parents)
    return _Selection(top, {f: n for n, f in enumerate(files)}, folders, set())


def _only_hands_out(config: pytest.Config) -> bool:
    """Whether this is xdist's controller: it collects nothing, and its workers are given its
    arguments, from which each makes the selection for itself."""
    return config.getoption("dist", "no") != "no" and not hasattr(config, "workerinput")


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_collection(session: pytest.Session) -> Generator[None, object, object]:
    config = session.config
    if _only_hands_out(config) or (found := _selection(config)) is None:
        return (yield)
    config.stash[_SELECTION] = found
    named, config.args = config.args, [str(found.top)]
    try:
        return (yield)
    finally:
        config.args = named


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_ignore_collect(
    collection_path: Path, config: pytest.Config
) -> Generator[None, object, object]:
    """The selection's word is the last one: of a file named on the command line pytest asks no
    plugin and no option either."""
    asked = yield
    if (found := config.stash.get(_SELECTION, None)) is None:
        return asked
    if collection_path in found.order:
        found.seen.add(collection_path)
        return False
    return collection_path not in found.folders


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """In the order of the command line, before any other plugin orders or drops an item."""
    if (found := config.stash.get(_SELECTION, None)) is None:
        return
    if missing := [str(f) for f in found.order if f not in found.seen]:
        raise pytest.UsageError(f"named, but not collected: {', '.join(missing)}")
    items.sort(key=lambda item: found.order[item.path])
