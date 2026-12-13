"""Which inherited variables would lead a lane back to the person's own files (HYB-co-isolation).

A lane gets a private HOME, so an agent's config, session store and login default to that home.
A variable that MOVES one of them (an XDG base directory, or an agent's own home or config
variable) overrides the default: carried over by ``[lanes].pass_env`` it points the lane at the
files of a user-run session of the same harness. Such a variable is not inherited unless a person
names it in ``[lanes].share_home_vars`` (operator-only). What ddflow itself sets for the lane
(its temp root, its private MCP home) is not inherited and is not touched here.

No agent is named here: the variables of each harness are descriptor data (``[mcp].home_env``
and ``[env].home_vars``), shipped and project ones together, so an override can add but never
remove one.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...adapters import env as ENV
from .. import harnessreg as HR

#: The XDG base directory specification's variables: they move config, data, state and cache of
#: any program that follows it, so they are a fact of the protocol, not of one agent.
XDG_HOME_VARS = (
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_RUNTIME_DIR",
    "XDG_STATE_HOME",
)


def home_vars(root: Path | None) -> frozenset[str]:
    """Every variable that moves an agent's files, as the project ``root`` sees the harnesses.
    ``DescriptorError`` when a project override cannot be read (the caller refuses the launch)."""
    found = set(XDG_HOME_VARS)
    for h in (*HR.load(), *HR.load_in(root)):
        if h.mcp.home_env:
            found.add(h.mcp.home_env)
        if h.env:
            found.update(h.env.home_vars)
    return frozenset(found)


@dataclass(frozen=True)
class Inherited:
    """``names`` to inherit, and ``withheld``: the ones the launcher had that are not passed."""

    names: tuple[str, ...]
    withheld: tuple[str, ...] = ()

    @property
    def note(self) -> str:
        """What the launch reports, "" when nothing was held back."""
        if not self.withheld:
            return ""
        return (
            f"lane home isolation: not inherited: {', '.join(self.withheld)} (each would point "
            "the lane at your own agent files); to share one on purpose name it in "
            "[lanes] share_home_vars"
        )


def inherited(cfg: Any, root: Path | None, names: Sequence[str]) -> Inherited:
    """``names`` (``[lanes].pass_env``) without the home-moving variables not shared on purpose."""
    held = home_vars(root) - set(cfg.lanes.share_home_vars)
    return Inherited(
        tuple(n for n in names if n not in held),
        tuple(n for n in names if n in held and ENV.DEFAULT.get(n) is not None),
    )
