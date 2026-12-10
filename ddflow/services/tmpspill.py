"""Harness tool-output spill in the lane temp folder (DX-lane-tool-output-tmp).

The lane folder (`services.tmproot`) is exported to every child as ``TMPDIR``/``TMP``/``TEMP``;
this module is the rest of the contract, driven by `[tmp]` config until a harness descriptor
field replaces it: extra variables a harness reads for its own spill (``spill_env``), the
harnesses that cannot relocate it (``spill_unrelocatable``, reported, never claimed isolated),
and the bound on the spill files (``spill_globs``, ``spill_max_bytes``)."""

from __future__ import annotations

import fnmatch
import os
from pathlib import Path

from ..config import Config
from ..infra import fsio as IFS


def env_names(cfg: Config, lane_path: str) -> dict[str, str]:
    """``spill_env`` names (any legal variable name) pointed at the lane folder."""
    return {
        n: lane_path
        for n in cfg.tmp.spill_env
        if isinstance(n, str) and n and "=" not in n and "\x00" not in n
    }


def gap(cfg: Config, harness: str, system: bool) -> str:
    """Why this harness's tool-output spill is NOT confined to the lane folder ("" when the
    contract holds): the system temp is in use, or `[tmp].spill_unrelocatable` lists it."""
    if system:
        return (
            "the system temp is in use ([tmp].allow_system or an outside [tmp].root): "
            "tool-output spill is not isolated"
        )
    if harness in cfg.tmp.spill_unrelocatable:
        return (
            f"harness {harness!r} cannot relocate its tool-output spill: "
            "it may write outside the lane temp folder"
        )
    return ""


def _size(p: Path) -> int:
    """Bytes of one entry, skipping files and subdirectories that vanish mid-count."""
    try:
        if p.is_symlink() or not p.is_dir():
            return p.lstat().st_size
    except OSError:
        return 0
    total = 0
    for root, _, files in os.walk(p, onerror=lambda _: None):
        for name in files:
            f = Path(root) / name
            try:
                if not f.is_symlink() and f.is_file():
                    total += f.lstat().st_size
            except OSError:
                continue
    return total


def _entries(lane: Path, cfg: Config) -> list[tuple[float, int, Path]]:
    """Direct children of the lane folder whose NAME matches a `[tmp].spill_globs` pattern
    (fnmatch on the name: ``..``, ``.`` or a pattern with a separator reach nothing else)."""
    pats = [p for p in cfg.tmp.spill_globs if isinstance(p, str) and p]
    try:
        names = sorted(p.name for p in lane.iterdir())
    except OSError:
        return []
    out = []
    for p in (lane / n for n in names if any(fnmatch.fnmatchcase(n, g) for g in pats)):
        try:
            out.append((p.lstat().st_mtime, _size(p), p))
        except OSError:
            continue
    return sorted(out)


def trim(lane: Path, cfg: Config) -> int:
    """Remove the OLDEST spill entries of the lane folder until the rest fit
    `[tmp].spill_max_bytes` (0 removes every one); returns the bytes removed. A symlink is
    unlinked, never followed; an entry that cannot be removed is retried at the next launch."""
    if not lane.is_dir():
        return 0
    entries = _entries(lane, cfg)
    total = sum(size for _, size, _ in entries)
    cap = int(cfg.tmp.spill_max_bytes)
    removed = 0
    for _, size, p in entries:
        if cap and total <= cap:
            break
        try:
            if p.is_dir() and not p.is_symlink():
                IFS.rmtree_owned(p)
            else:
                p.unlink()
        except OSError:
            continue
        total -= size
        removed += size
    return removed
