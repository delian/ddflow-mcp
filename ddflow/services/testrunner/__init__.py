"""Test runners: which one reads the project's test command, and the adapters behind the port.

`resolve(command, cfg)` answers with the `TestRunner` (`ddflow.adapters.test_runner`) that
recognises the project's configured command: the `[test_runner]` kind when one is declared, else
the first built-in (pytest, then Go, Cargo, Jest/Vitest, CTest). None means no runner reads the
command: callers record the proof unavailable or partial, never a pass.

Callers that hold no `Config` pass the ``root`` they run in; its `[test_runner]` section is read
(cached on the layer files' times).
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from ...adapters.env import DEFAULT as ENV
from ...adapters.test_runner import TestRunner as _Port
from ...config import Config
from ...config_sections._layers import layer_path
from .declared import PRESETS, DeclaredRunner, Spec, from_config
from .pytest_runner import PytestRunner
from .readers import other_failures, set_regex

PYTEST = PytestRunner()
_BUILTIN: tuple[_Port, ...] = (PYTEST, *(DeclaredRunner(p) for p in PRESETS.values()))

_CFG_CACHE: dict[Path, tuple[tuple[int, ...], Any]] = {}
#: Roots kept; the oldest goes first (a long-lived server walks many temporary worktrees).
_CACHE_MAX = 64
_CACHE_LOCK = threading.Lock()


class _Unreadable:
    """What `config_for` answers for a root whose config cannot be read: no runner is guessed."""


UNREADABLE = _Unreadable()


def _stamp(root: Path) -> tuple[int, ...]:
    stamps = []
    for layer in ("file", "local"):
        try:
            stamps.append(layer_path(root, layer).stat().st_mtime_ns)
        except OSError:
            stamps.append(0)
    stamps.append(hash(tuple(sorted(i for i in ENV.snapshot().items() if "TEST_RUNNER" in i[0]))))
    return tuple(stamps)


def config_for(root: Path | None) -> Any:
    """The `Config` of ``root``; None when there is no root, `UNREADABLE` when it cannot be read
    (a project that declares a runner must not silently get a guessed one)."""
    if root is None:
        return None
    stamp = _stamp(root)
    hit = _CFG_CACHE.get(root)
    if hit and hit[0] == stamp:
        return hit[1]
    try:
        cfg = Config.load(root)
    except (OSError, ValueError, KeyError, TypeError):  # unreadable: no declared runner
        cfg = UNREADABLE
    with _CACHE_LOCK:
        while len(_CFG_CACHE) >= _CACHE_MAX:
            _CFG_CACHE.pop(next(iter(_CFG_CACHE)), None)
        _CFG_CACHE[root] = (stamp, cfg)
    return cfg


def resolve(command: str, cfg: Any = None, root: Path | None = None) -> _Port | None:
    """The runner that recognises ``command``, or None."""
    cfg = cfg if cfg is not None else config_for(root)
    if cfg is UNREADABLE:
        return None
    try:
        section = cfg.test_runner
    except AttributeError:
        section = None  # no config, or a stand-in without the section
    kind = section.kind if section is not None else "auto"
    spec = from_config(cfg) if section is not None else None
    if spec is not None:
        runner = DeclaredRunner(spec)
        return runner if runner.recognizes(command) else None
    if kind == "pytest":
        return PYTEST if PYTEST.recognizes(command) else None
    return next((r for r in _BUILTIN if r.recognizes(command)), None)


def reader_for(command: str, cfg: Any = None, root: Path | None = None) -> _Port:
    """The runner that reads ``command``; one no runner recognises is read as pytest's, the
    conservative reading (an unreadable command stops early and takes no appended option)."""
    return resolve(command, cfg, root) or PYTEST


def activate(cfg: Any) -> None:
    """Remember, for THIS context (thread or task), the `[test_runner].failure_regex` of ``cfg``
    so a gate's output evidence reads the failures it names (the evidence builder holds no
    config)."""
    try:
        section = cfg.test_runner
    except AttributeError:
        section = None
    pattern = section.failure_regex if section is not None else ""
    fields = None
    if section is not None and getattr(section, "result_format", "") == "json-lines":
        fields = (section.json_test_field, section.json_status_field, section.json_fail_value)
    set_regex(pattern, fields)


__all__ = [
    "PYTEST",
    "UNREADABLE",
    "DeclaredRunner",
    "PytestRunner",
    "Spec",
    "activate",
    "config_for",
    "other_failures",
    "reader_for",
    "resolve",
]  # fmt: skip
