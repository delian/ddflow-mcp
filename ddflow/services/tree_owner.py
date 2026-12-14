"""Whose working tree a CLI command is standing in (B11e4c5a185).

`claim` adopts the linked worktree it is run from: an agent its harness already isolated
works there, and a second tree would strand its work. But a subagent's shell often runs
in its PARENT's harness tree, and `ddflow --agent sub-1 claim T1` from there bound T1 to
the parent's tree and branch -- the CLI twin of B7c7a0d9222, where the MCP surface knows
the connection's identity and can compare. The CLI has no connection, so it asks the log.

A linked tree is someone ELSE's when the identity derived from it -- what an agent
standing in it is called by default -- is not the caller, and that identity has written
to the log: somebody has been working there under that name. Then the command is
answered as from the primary (`Ctx.called_from`): a claim makes a tree of its own, and
gate run, merge, review and tests take the item's tree or branch, not the parent's.
The identity whose claim last bound the tree is its owner too, until another adopts it.
A tree is also someone's when an identity ADOPTED it (`worktree.adopted` names the tree's
path and the adopter): a parent that always passes `--agent` never writes under the
derived name, but its own adoption says whose tree this is (B-declared-tree-owner).
Everything else still adopts:

* no identity named (the caller IS the derived one, as before);
* the tree's own identity named explicitly;
* a named agent alone in a tree nobody has worked in under its derived identity -- the
  harness-isolated agent that names itself, which adoption exists for.

Not "never adopt under a foreign --agent", which is what MCP does: MCP KNOWS the
connection's identity is the one standing in the tree, and the CLI does not -- a named
agent adopting its own harness tree is established behaviour that tests rely on. The
limit that leaves: a tree whose occupant has never written under its derived identity
cannot be told from a harness-isolated agent's fresh tree, and is adopted. That
includes a declared-identity parent that has not yet claimed anything from its tree --
and the first identity to adopt a tree owns it: a subagent that claims from its parent's
tree BEFORE the parent has is indistinguishable from a harness-isolated agent, so it takes
the tree and the parent then gets a tree of its own (safe, just not the one it stands in).
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from ..infra import worktree as W
from ..infra.log import default_agent_id, tree_agent_ids


def foreign_tree_owner(repo: Path, called_from: Path, agent: str, events: Iterable) -> str:
    """The identity whose working tree ``called_from`` is, when it is not ``agent``'s; "".

    ``agent`` is the caller's resolved identity; ``events`` the log, read once by the
    caller (a claim reads it anyway).
    """
    here = W.current(called_from)
    if here is None or not agent or agent == default_agent_id(repo):
        return ""
    own = tree_agent_ids(here.path, repo)
    if agent in own:
        return ""
    stored = W.store_path(repo, here.path)
    adopter = ""
    inferred = ""
    leased = ""  # who was last bound to this tree by a claim
    for e in events:
        if e.kind == "lease.acquired" and e.data.get("worktree") == stored:
            leased = e.agent
        if e.kind == "worktree.adopted" and e.data.get("path") == stored:
            if e.agent == agent:
                return ""  # the caller adopted this very tree before: it is theirs
            leased = ""  # another identity took the tree after that claim
            adopter = adopter or e.agent
        elif not inferred and e.agent in own:
            inferred = e.agent
    # A claim that rebinds an item's own tree records no adoption: its holder is not a
    # visitor in the tree of whoever made it (Bci-tested-base).
    return "" if leased == agent else adopter or inferred
