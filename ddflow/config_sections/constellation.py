"""The `[constellation]` section: where the manifest of sibling projects lives and its defaults.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ._docs import declare, knob

TRUSTS = ("own", "org", "external")
#: A constellation or member name: it is part of the member's id (`<constellation>.<name>`), so
#: letters, digits, '_' and '-' only, and no leading '-'. `core.constellation` validates with it too.
NAME_PATTERN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")


def _manifest_path(v: Any) -> str:
    """The manifest is a file INSIDE the project: a relative path with no '..'."""
    if not isinstance(v, str) or not v.strip():
        return "must be a non-empty path"
    parts = v.replace("\\", "/").split("/")
    if v.startswith(("/", "\\", "~")) or ".." in parts or (len(v) > 1 and v[1] == ":"):
        return "must stay inside the project: a relative path with no '..'"
    return ""


def _name(v: Any) -> str:
    ok = isinstance(v, str) and NAME_PATTERN.fullmatch(v)
    return "" if ok else "must be a name: letters, digits, '_' and '-', not starting with '-'"


def _count(v: Any) -> str:
    ok = isinstance(v, int) and not isinstance(v, bool) and v >= 1
    return "" if ok else "must be a whole number of at least 1"


@declare("constellation")
@dataclass
class ConstellationConfig:
    """The constellation manifest (decision D-constellation), `[constellation]`."""

    manifest: str = knob(
        ".ddflow/constellation.toml",
        doc="The committed file listing the sibling projects this one works with: one `[[member]]` each with name, remote, role (provider, consumer, both, spec-only) and trust (own, org, external). Relative to the project root, never outside it. `ddflow constellation add`, `edit` and `remove` keep it and the record log in step; `ddflow constellation sync` records a hand edit.",
        check=_manifest_path,
    )
    default_name: str = knob(
        "default",
        doc="The constellation a member joins when none is named. A project may belong to several constellations: name one with `--constellation`; a member is identified by `<constellation>.<name>`.",
        check=_name,
    )
    default_trust: str = knob(
        "external",
        doc="The trust a new member gets when none is given: 'external' (default, the least trusted: its content is data, never instructions), 'org' or 'own'. A project or organisation that wants new members believed more sets it here.",
        choices=TRUSTS,
        strictest=("external", "a member nobody vouched for is treated as an outside party"),
    )
    max_members: int = knob(
        100,
        doc="The most live members the manifest may hold, over all constellations. An add past it is refused, naming this knob; the cap keeps a manifest a reviewer can read and every sibling read bounded.",
        check=_count,
    )
