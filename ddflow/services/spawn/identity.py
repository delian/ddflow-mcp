"""Launch identity resolution and projection for spawn plans."""

from __future__ import annotations

import shlex
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from ...config_sections.naming import NamingConfig
from ...core import agentname, naming

if TYPE_CHECKING:
    from .plan import Spec


class ResumeRequiresCLI(naming.NameRefused):
    def __init__(self, name: str, item: str) -> None:
        self.next_call = shlex.join(["ddflow", "--agent", name, "brief", item])
        super().__init__(f"resume the worktree under its recorded CLI identity {name!r}")


def identity_refusal(exc: naming.NameRefused, retry: str) -> dict[str, str]:
    """One configuration or collision refusal for all launch routes."""
    if isinstance(exc, ResumeRequiresCLI):
        return {"code": "resume_requires_cli", "reason": str(exc), "next": exc.next_call}
    if isinstance(exc, naming.NameCollision):
        return {"code": "identity_collision", "reason": str(exc), "next": retry}
    return {
        "code": "identity_configuration",
        "reason": str(exc),
        "next": "ddflow config --explain --filter naming",
    }


def agent_name(
    spec: Spec,
    *,
    config: Any | None = None,
    taken: Iterable[str] = (),
    current: str = "",
    hostname: str = "",
    reserve: Callable[[str], None] | None = None,
) -> str:
    """One fresh launch identity under the shared naming policy (or the recorded resume name).

    Randomness, not a worker/item counter, makes independent identical and offline launches
    distinct. The caller gathers taken shard, lease and registry identities; every comparison
    and collision retry stays in ``core.naming``.
    """
    if current and not agentname.is_valid(current):
        raise ResumeRequiresCLI(current, spec.item)
    return naming.generate(
        config or NamingConfig(),
        role=spec.item or "worker",
        family=spec.worker,
        hostname=hostname,
        taken=taken,
        current=current,
        reserve=reserve,
    ).name


def identity_for(name: str) -> dict[str, Any]:
    return {
        "agent": name,
        "env": {"DDFLOW_AGENT": name},
        "flag": f"--agent {name}",
        "mcp": {"as_agent": name},
    }
