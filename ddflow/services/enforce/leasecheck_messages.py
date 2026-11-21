"""The refusal text for a write no lease covers (split out of `leasecheck.py`, r-small-files)."""

from __future__ import annotations

import glob
import json
import shlex

from ...config import Config
from ...core import clock
from ...core.globs import inside as path_in_glob
from ...core.model import Lease
from .hooks import MAX_LISTED_PATHS


def _lapsed_lines(
    item_id: str, lease: Lease, now: float, me: str, *, allowed: bool = False
) -> list[str]:
    """What to say about a lapsed lease on this work: when it lapsed, and how to renew
    it -- as its holder, since a heartbeat from the tree will not revive an expired one.

    Matched by the tree alone (the holder is not the identity this hook resolved), the
    committer is USUALLY the holder under a derived name, but may be someone `recover`
    sent to take the abandoned work over. Both readings are offered rather than telling
    a newcomer to resurrect a claim its holder abandoned.
    """
    idle = clock.fmt_age(now - lease.renewed_at, "min")
    ago = clock.fmt_age(max(0, now - lease.renewed_at - lease.ttl_s), "min")
    ttl = clock.fmt_age(lease.ttl_s, "min")
    whose = "Your lease" if lease.holder == me else "The lease"
    lines = [
        f"{whose} on {item_id} (held by {lease.holder}) LAPSED {ago} ago: no",
        f"heartbeat for {idle}, past its {ttl} TTL, and nobody has taken",
        "it over.",
    ]
    if allowed:
        return [
            *lines,
            f"Renew it so later commits are not on a lapse: ddflow --agent {lease.holder} heartbeat {item_id}",
            "",
        ]
    if lease.holder == me:
        lines += ["Renew it, then commit again:"]
    else:
        lines += [f"This is that item's tree. If you are {lease.holder}, renew it, then commit:"]
    lines.append(f"    ddflow --agent {lease.holder} heartbeat {item_id}")
    if lease.holder != me:
        # The path `claim`'s own refusal names (`_claim_blocker`): a bare claim of an
        # expired lease is refused, since a crashed agent's tree often holds finished
        # work, and `--force` would also waive the dependency and overlap checks.
        lines += [
            f"If you are not {lease.holder}, the work was abandoned; take it over by:",
            f"    ddflow recover --item {item_id}    # what its tree holds; salvage it",
            f"    ddflow release {item_id} --note salvaged",
            f"    ddflow claim {item_id}",
        ]
    return [*lines, ""]


def _derived_identity_lines(me: str, held_by: dict[str, Lease]) -> list[str]:
    """Nobody said who is committing, so the identity was derived from this tree -- and
    "ANOTHER agent" may be the committer itself, working outside its item's tree under
    a name it declared only to its claim (an MCP `as_agent`, a `--agent`). The hook
    cannot tell (B9aeb141b9a); it says how the name was found and what the holder
    should do, rather than blaming it for its own lease.
    """
    lines = [
        f"Nothing declared who is committing, so this hook named you {me}, from this",
        "tree. If you ARE one of the holders above, you are outside its item's tree:",
    ]
    for item_id, lease in held_by.items():
        where = lease.worktree or "(no tree recorded)"
        lines += [
            f"  {lease.holder} on {item_id}: commit in {where},",
            f"    or declare yourself:  DDFLOW_AGENT={lease.holder} git commit ...",
        ]
    return [*lines, ""]


def _add_globs_arg(paths: list[str]) -> str:
    """The already-shell-quoted `--add-globs` VALUE for the advice: ONE JSON array,
    each staged path `glob.escape`d, wrapped by `shlex.quote`. Every other notation
    splits on commas (`globspec.parse`), so a staged path holding a comma would be
    printed as a command that ADDS DIFFERENT globs; JSON keeps each path whole,
    `glob.escape` keeps metacharacters literal (a staged `src/a[b].py` must not
    become a class matching `src/ab.py`), and `shlex.quote` keeps the printed
    command copy-runnable (rubber_duck/critic rounds on DX-hook-suggests-add-globs)."""
    return shlex.quote(json.dumps([glob.escape(p) for p in paths]))


def _uncovered_message(
    cfg: Config,
    state,
    uncovered: list[str],
    stolen: dict[str, str],
    lapsed: list,
    mine: list[str],
    me: str,
    now: float,
    mode: str,
    agent: str,
) -> str:
    """The refusal / warning text for staged paths no lease I hold covers."""
    lines = [
        f"ddflow: {len(uncovered)} staged path(s) are not covered by a lease you hold.",
        "",
    ]
    for p in uncovered[:MAX_LISTED_PATHS]:
        lines.append(f"  {p}" + (f"   <-- held by {stolen[p]}" if p in stolen else ""))
    if len(uncovered) > MAX_LISTED_PATHS:
        lines.append(f"  ... and {len(uncovered) - MAX_LISTED_PATHS} more")
    lines.append("")
    widen = _add_globs_arg(uncovered)
    if stolen and all(v.endswith(f"({me})") for v in stolen.values()):
        lines += [
            f"These paths belong to another item YOU hold, bound to a tree of its own: "
            f"commit them there, or widen THIS item's claim "
            f"(`ddflow update <ID> --add-globs {widen}`).",
            "",
        ]
    elif stolen:
        lines += [
            "STOP: paths marked above are leased by ANOTHER agent. Committing them races",
            "that agent's work. Coordinate, or wait for the lease to be released.",
            "",
        ]
        # `_load` writes the derived name back into cfg.agent.id; its source says so.
        derived = not cfg.agent.id or cfg.sources.get("agent.id") == "derived"
        if not agent and derived:
            held_by = {
                item_id: lease
                for item_id, lease in state.active_leases(now, cfg.lease.grace_s).items()
                if any(path_in_glob(p, g) for p in stolen for g in lease.globs)
            }
            lines += _derived_identity_lines(me, held_by)
    for item_id, lease in lapsed:
        lines += _lapsed_lines(item_id, lease, now, me)
    held = ", ".join(mine) if mine else "(no live lease)"
    if lapsed and not mine:
        held = "nothing live (the lease above lapsed)"
    lines += [
        f"You hold: {held}",
        "",
        "Otherwise, claim the work or widen the claim you already hold:"
        if lapsed
        else "Fix by claiming the work, or by widening the claim you already hold:",
        "    ddflow next                     # what may be started",
        "    ddflow claim <ID>                # lease it and get a worktree",
        f"    ddflow update <ID> --add-globs {widen}  # add THESE paths;"
        " --globs would replace the list",
        "",
        f'Policy is [enforce].commit_without_lease = "{mode}" in .ddflow/config.toml.',
    ]
    return "\n".join(lines)
