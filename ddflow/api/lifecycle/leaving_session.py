"""Whose claim a caller under a tree-default name may leave (Bb065a37591, Bd7bb244b65).

`stop` and `pause` (`leaving.py`) ask here whether the caller is the control session that made
a claim held under its own NAME. A tree-derived default name is a place, shared by every
process standing in that tree; the claiming control session, recorded with the lease
(`services/lanes/owner.py`), tells the holder from a reviewer or tool run there afterwards.
*Extracted from `leaving.py` for the module-line budget (`no_area_module_is_a_monolith`).
"""

from __future__ import annotations

from ...services.lanes import owner as OW


def _wears(log, cfg, lease=None) -> str:
    """Why the caller only WEARS its name, "" when the name is its own (Bb065a37591).

    A caller that named nobody resolves to the tree-derived default, which every process in
    that tree shares: the holder that claimed with no `--agent`, and a reviewer agent run there
    afterwards. The control session that made the claim tells them apart (`lane.owned`). A
    caller that says who it is (`--agent`, `DDFLOW_AGENT`, a declaration, config) is not asked:
    a lane resumed in a new session under its own name is still itself.

    Ports: the owner records come from the event log this command holds, and the caller's
    control session from `owner.current_instance` (the process tree and the harness session
    files through `infra.procowner`, the environment through the Env port, the session
    variables from the harness descriptors). Nothing here reads the environment itself."""
    if cfg.sources.get("agent.id", "default") != "derived":
        return ""
    since = float(lease.acquired_at) if lease is not None else 0.0
    return OW.not_the_claimer(
        log.read_all(), cfg, log.agent_id, OW.current_instance(cfg), since=since
    )


def _acts_as(log, cfg, lease=None) -> str:
    """Whose leases the caller may leave: its own identity's, or nobody's while it only wears
    the name of a claim another control session made."""
    return "" if _wears(log, cfg, lease) else log.agent_id


def _not_its_session(log, cfg, item: str = "", lease=None) -> str:
    """What to tell a caller that wears a holder's name from another control session, "" for
    any other caller. Names the two ways on: say who you are, or claim from this session."""
    why = _wears(log, cfg, lease)
    if not why:
        return ""
    again = f"`ddflow claim {item}`" if item else "`ddflow claim <item>`"
    return (
        f"{log.agent_id} is this tree's default name, and {why}: a live claim is left "
        f"only by the session that made it. A reviewer or tool run in the tree has nothing to "
        f"stop. If the work is yours from a new session, {again} again here (this session "
        f"becomes the owner), or name yourself with --agent."
    )


def _nothing_held(log, cfg, st) -> str:
    """Why `stop` has nothing to leave: the caller holds nothing, or only wears the name of
    live claims another control session made (which it then names)."""
    worn = sorted(
        iid
        for iid, it in st.items.items()
        if it.lease and it.lease.holder == log.agent_id and not it.removed and not it.terminal
    )
    why = _not_its_session(log, cfg, worn[0], st.items[worn[0]].lease) if worn else ""
    return f"{log.agent_id} holds nothing" + (f": {why}" if why else "")
