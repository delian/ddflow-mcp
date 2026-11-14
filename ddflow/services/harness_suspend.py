"""Suspended harnesses: descriptors that stay, support that is paused.

`[harness].suspended` lists harness ids ddflow neither offers nor writes for (default
`["glm"]`, operator decision D-zcode-support-suspended-2026-11-14). The descriptor, the
delta note and the research stay in the repository, and the id still loads by name, so
resuming is one config line. This module is the one place that answers "is it suspended?"
and the one place that words the answer, so adopt, setup, onboard, the companion writer, the
docs refresh, `harness list` and `doctor` cannot drift.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import harnessreg as HR

#: The knob, as `ddflow config --set` spells it.
KNOB = "harness.suspended"


def suspended_ids(cfg: Any) -> frozenset[str]:
    """The ids `[harness].suspended` names (a descriptor need not exist for each)."""
    return frozenset(cfg.harness.suspended)


def resume_hint(harness_id: str) -> str:
    """The one line that resumes `harness_id`."""
    return f"ddflow harness resume {harness_id}"


def label(harness_id: str) -> str:
    """The product's display name, or the id when no descriptor is loaded."""
    h = HR.get(harness_id)
    return (h.title or h.id) if h is not None else harness_id


def note(harness_id: str) -> str:
    """What is said instead of writing for a suspended harness."""
    return (
        f"{label(harness_id)} ({harness_id}) support is suspended: nothing is installed or "
        f"updated; remove {harness_id} from [harness].suspended to resume "
        f"(`{resume_hint(harness_id)}`)"
    )


def split(agents: Iterable[str], cfg: Any) -> tuple[list[str], list[str]]:
    """`(active, suspended)` of `agents`, each in the order given."""
    off = suspended_ids(cfg)
    active = [a for a in agents if a not in off]
    return active, [a for a in agents if a in off]


def notes(suspended: Iterable[str]) -> list[str]:
    return [note(a) for a in suspended]


def existing_files(repo: Path, cfg: Any) -> list[tuple[str, str]]:
    """`(harness id, path)` for each suspended harness whose MCP config file exists in `repo`.

    A file an earlier adopt wrote stays: nothing deletes it, doctor says it is stale."""
    out = []
    for hid in sorted(suspended_ids(cfg)):
        h = HR.get(hid)
        if h is not None and h.mcp.path and (Path(repo) / h.mcp.path).is_file():
            out.append((hid, h.mcp.path))
    return out


def stale_file_note(harness_id: str, path: str) -> str:
    """The note for a config file an earlier adopt wrote for a harness that is now suspended."""
    return (
        f"{harness_id}: {path} was written by an earlier adopt and is left as it is: "
        f"{note(harness_id)}; delete the file by hand if it is unwanted"
    )


def doctor_notes(repo: Path, cfg: Any) -> list[str]:
    """One note per suspended harness whose config file exists in `repo`."""
    return [stale_file_note(h, p) for h, p in existing_files(repo, cfg)]


def default_suspended() -> frozenset[str]:
    """The shipped default, for views that have no project (the README agents table)."""
    from ..config import Config

    return suspended_ids(Config())
