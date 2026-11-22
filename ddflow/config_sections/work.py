"""The `[work]` section: the durable work directory per lane or item (RS-durable-work-dir).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PureWindowsPath

from ._docs import declare, int_at_least, knob


def _inside_repository(v: object) -> str:
    if not isinstance(v, str) or not v.strip():
        return "a folder path relative to the repository"
    parts = v.replace("\\", "/").split("/")
    win = PureWindowsPath(v)
    if v.startswith(("/", "~")) or ".." in parts or win.drive or win.root:
        return "a path inside the repository (no leading / or ~, no ..)"
    return ""


@declare("work")
@dataclass
class WorkConfig:
    dir: str = knob(
        ".ddflow/local/work",
        doc="The folder, relative to the repository, that holds one durable work directory per lane or item (`ddflow work path <name>` prints and creates it): the lane brief, rollback files, salvage patches and review outputs that must survive a restart that wipes /tmp. Keep it inside the git-ignored `.ddflow/local` layer.",
        check=_inside_repository,
    )
    max_bytes: int = knob(
        104_857_600,
        doc="Most bytes one work directory may hold. `ddflow work path` refuses a directory past it and says its size, and a brief is not written into one. 0 refuses every directory that holds anything.",
        check=int_at_least(0),
    )
    scan_max_files: int = knob(
        20_000,
        doc="Most files counted when measuring one work directory; a bigger directory is reported as measured so far (a count with a '+').",
        check=int_at_least(1),
    )
    list_max: int = knob(
        50,
        doc="Most work directories `ddflow work list` prints, newest first; the rest are counted.",
        check=int_at_least(1),
    )
