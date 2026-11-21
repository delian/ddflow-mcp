"""The git reads behind submodule detection (CN-submodule-detect): one home for them.

`declared` reads `.gitmodules`, `gitlinks` lists the index's mode-160000 entries, `toplevel`
asks which repository git answers for at a path. Each returns None when git could not tell,
so "could not tell" is never read as "no submodules".
"""

from __future__ import annotations

import re
from pathlib import Path

from . import git as G

GITLINK_MODE = "160000"
_STAGE_FIELDS = 3  # mode, object, stage
#: What git (run with LC_ALL=C) says of a directory that is no repository.
_NOT_A_REPO = "not a git repository"
_KEY = re.compile(r"submodule\.(?P<name>.+)\.(?P<field>path|url)\Z")


def _name(raw: bytes) -> str:
    """A git record as the filesystem spells it (undecodable bytes kept, never an error)."""
    return raw.decode("utf-8", "surrogateescape")


def declared(repo: Path | str) -> dict[str, str] | None:
    """``{path: url}`` of `.gitmodules`; {} with no such file; None when git could not read it."""
    marker = Path(repo) / ".gitmodules"
    if not marker.exists() and not marker.is_symlink():
        return {}
    if not marker.is_file():
        return None  # a directory or a broken link there: git cannot read it, so say so
    r = G.run(
        repo,
        "config",
        "-f",
        ".gitmodules",
        "-z",
        "--get-regexp",
        r"^submodule\..*\.(path|url)$",
        binary=True,
    )
    if r.code == 1:
        return {}  # a file with no submodule entry
    if not r.ok or r.out_bytes is None:
        return None
    by_name: dict[str, dict[str, str]] = {}
    for rec in r.out_bytes.split(b"\0"):
        key, _, value = _name(rec).partition("\n")
        m = _KEY.fullmatch(key)
        if m:
            by_name.setdefault(m["name"], {})[m["field"]] = value
    return {f["path"].strip("/"): f.get("url", "") for f in by_name.values() if "path" in f}


def gitlinks(repo: Path | str) -> dict[str, str] | None:
    """``{path: commit}`` of every gitlink in the index; None when git could not list them."""
    r = G.run(repo, "ls-files", "--stage", z=True, timeout=G.LISTING_TIMEOUT)
    if not r.ok and _NOT_A_REPO in r.err:
        return {}  # a directory that is no repository has no submodules (ddflow runs there too)
    if not r.ok or r.out_bytes is None:
        return None
    found: dict[str, str] = {}
    for rec in r.out_bytes.split(b"\0"):
        meta, _, path = _name(rec).partition("\t")
        parts = meta.split()
        if len(parts) == _STAGE_FIELDS and parts[0] == GITLINK_MODE:
            found[path] = parts[1]
    return found


def toplevel(path: Path | str) -> tuple[str, str]:
    """``(the work tree git answers for at path, "")``, or ``("", why git could not say)``."""
    r = G.run(path, "rev-parse", "--show-toplevel", timeout=G.PROBE_TIMEOUT)
    return (r.out, "") if r.ok else ("", r.text())
