"""Stream rules shipped with the package (HR-streams).

The rule files that map a headless agent's JSON lines to lane events were read only from the
project's `<[lanes].stream_rules_dir>/<harness>.toml`, so a new harness could not ship its own.
A harness may now carry `ddflow/templates/streams.d/<harness>.toml` (data, the same `[[rule]]`
tables); a project file of the same name REPLACES it, whole. Nothing here guesses: a harness with
neither file has no rules.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..adapters import toml as TOML
from ..infra import paths

#: A harness id is a plain file stem.
_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def packaged_dir() -> Path:
    return paths.package_dir() / "templates" / "streams.d"


def packaged_path(harness: str) -> Path | None:
    """The packaged rules file of ``harness``, or None (a bad id, or none shipped)."""
    if not _ID.fullmatch(harness):
        return None
    p = packaged_dir() / f"{harness}.toml"
    return p if p.is_file() else None


def read(path: Path) -> dict[str, Any]:
    """The TOML table of a rules file (the caller maps its errors)."""
    return TOML.DEFAULT.read(path)
