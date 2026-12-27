"""Who is calling: the identity resolver the CLI, the typed api layer, the hooks and
onboarding share, and the B190 lease re-homing.

`resolve(root, cfg, declared)` answers `AgentId(id, source)` instead of each caller building
the log's agent from its own copy of the precedence: an explicit declaration, then
`DDFLOW_AGENT` (only while the config value is just its default), then `[agent].id`, then the
tree-derived default. One unambiguous live lease on the calling root turns that default into
its holder's identity (B1d0b9c62f6); contested or ambiguous ownership keeps the derived name.
`open_log` is the shared "resolve, then open the log as that agent" step, and `bind` writes an
identity that differs from the config's back into it, with the layer that won, so
`config --explain` names it. The MCP surface asks it too, through `api.identity`.

Carrying this clone's leases across the B190 identity upgrade.

B190 gave derived ids a per-clone suffix: `{host}-{tree}` became `{host}-{tree}-{hex6}`.
A lease claimed before that kept the bare id as its holder, and every holder comparison
afterwards -- renew, claim, complete, merge, the gate lease-keeper, the scheduler -- read
it as a stranger's: heartbeat said "no lease held" and a re-claim was refused as held by
someone else, on the agent's own work.

Rather than teach eleven comparisons an alias, the lease MOVES, once, on the record: a
release by the bare id and an acquisition by the suffixed one, carrying the claim's
worktree, branch, globs and resources. Release first: an acquisition over a live lease
of another holder is a contest (B191), which is exactly what this is not.

A bare id is not proof of THIS clone: two clones with the same hostname and directory
name derived the same bare id -- the collision B190 ended -- and their claims sit in one
union-merged shard. So a lease moves only with local evidence that it is ours:

* it was acquired BEFORE this clone had a suffix (after that, this clone derives the
  suffixed id, so a later bare-id claim is another clone's), and
* its worktree is registered in THIS clone's git and checked out on the lease's
  branch. Stored paths are relative, so the other clone records the same path; only
  this clone's own worktree list can say the tree is here.

A lease with no worktree carries no such evidence and stays where it is: re-claim it
with `--agent <bare id>` (`as_agent` over MCP), the workaround B205 was filed with.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, NamedTuple

from ..adapters import proc as PROC
from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.env import DEFAULT as ENV
from ..config import Config, env_judged_by, settle_env
from ..core.model import Lease, State, fold
from ..infra import paths as PATHS
from ..infra import worktree as W
from ..infra.log import EventLog, bare_agent_id, clone_suffix_since, default_agent_id
from . import leases as L
from . import shardmarks  # noqa: F401  (registers the shard-mark append hook, Ba24a8d32ee)
from .approvals.env_guard import loosened
from .identity_alias import mapped as alias_of
from .logview import transaction_state


class AgentId(NamedTuple):
    """An identity and WHICH LAYER produced it: explicit, env, config or derived (the CLI
    adds ddflow_identify for a harness's declaration)."""

    id: str
    source: str


#: The environment variable a client presents its token in: an argument would sit in `ps`.
TOKEN_ENV = "DDFLOW_TOKEN"


@dataclass(frozen=True)
class Credential:
    """What a verified token proved (`services/auth.verify`): the caller's name and role, and
    whether that role is the operator's, decided against the role table at verification."""

    name: str
    role: str
    token_id: str
    operator: bool = False


_CREDENTIAL: ContextVar[Credential | None] = ContextVar("ddflow_credential", default=None)
_PROOF_REQUIRED: ContextVar[bool] = ContextVar("ddflow_proof_required", default=False)


def token_presented() -> bool:
    """Whether this process was handed a token to prove, read through the Env port."""
    return bool(ENV.get(TOKEN_ENV))


def credential() -> Credential | None:
    """The token this call proved, if it did."""
    return _CREDENTIAL.get()


def bind_credential(proof: Credential) -> None:
    """Hold ``proof`` for the rest of this CLI call (a server uses `with_credential`)."""
    _CREDENTIAL.set(proof)


def require_proof() -> None:
    """`[agent].require_operator_token` for this call: no marker is no longer a person."""
    _PROOF_REQUIRED.set(True)


@contextmanager
def with_credential(proof: Credential) -> Iterator[None]:
    """Hold ``proof`` for the calls made inside: one request of a server."""
    token, demand = _CREDENTIAL.set(proof), _PROOF_REQUIRED.set(False)
    try:
        yield
    finally:
        _CREDENTIAL.reset(token)
        _PROOF_REQUIRED.reset(demand)


def reads_the_log(cfg: Config, root: Path | str, declared: str = "") -> bool:
    """Whether naming this caller needs the leases: only a tree-derived name under the lane-tree
    rule does. Every other layer answers from the environment, the config or the token."""
    if _CREDENTIAL.get() is not None or not _TREE_RULE.get():
        return False
    return _named(root, cfg, declared).source == "derived"


def resolve(
    root: Path | str,
    cfg: Config | None = None,
    declared: str = "",
    *,
    state: State | Callable[[], State | None] | None = None,
) -> AgentId:
    """The identity a write will carry, and WHICH LAYER produced it.

    A verified token comes first and answers its own name: it is proof, the rest are claims.
    Then four layers: an explicit declaration (`declared`: `--agent`, `as_agent`, a harness's
    `ddflow_identify`) first; then `[agent].id` when a config layer sets it, which `DDFLOW_AGENT`
    does not override (the environment applies only while no config layer sets the key, by
    PROVENANCE: a file that sets it to "" still counts as setting it); then `DDFLOW_AGENT`; then
    the tree-derived default. ``declared`` is what the
    caller EXPLICITLY asked for and "" for nothing: passing a resolved value back in makes it
    look explicit, which is how `config --explain` once blamed the environment for a variable
    nobody had set.

    The layer is returned rather than inferred, because inferring it by comparing the result
    against each candidate is wrong whenever two candidates agree: with `DDFLOW_AGENT` unset
    and no `[agent].id`, the derived name differs from `cfg.agent.id` (`""`), so a
    value-comparison recorded the source as `env`. ``cfg`` is optional so callers below the
    config layer can still ask.

    The typed MCP path once called `EventLog(repo, "")`, which falls straight to the derived
    default and read neither the env var nor the config, so one connection's `ddflow_claim`
    and `ddflow_update` wrote into different shards (B88). One encoding, asked by every
    surface, is the fix.
    """
    if (proof := _CREDENTIAL.get()) is not None:
        return AgentId(proof.name, "token")  # a proof outranks every declaration, `as_agent` too
    return _aliased(root, cfg, _named(root, cfg, declared), state)


def _named(root: Path | str, cfg: Config | None, declared: str) -> AgentId:
    if declared:
        return AgentId(declared, "explicit")
    env = os.environ.get("DDFLOW_AGENT", "")
    if cfg is not None:
        if env and getattr(cfg, "sources", {}).get("agent.id", "default") == "default":
            return AgentId(env, "env")
        if getattr(getattr(cfg, "agent", None), "id", ""):
            return AgentId(cfg.agent.id, "config")
    elif env:
        return AgentId(env, "env")
    return AgentId(default_agent_id(root), "derived")


#: The commands that end the CALLER'S hold (`abandon` ends the item, whoever asks). Standing in a
#: lane's tree names the holder for every other command; for these the caller keeps the
#: tree-derived identity, which holds nothing unless the claim itself was made without a name: then
#: the unnamed caller IS the recorded holder, and may end its own claim. The CLI (`Ctx`) and the MCP server both read it.
ENDS_A_HOLD = frozenset({"stop", "pause", "release"})

#: Whether this call resolves the lane-tree rule. Every CLI invocation sets it (`Ctx`) and every
#: MCP call holds it for itself (`tree_identity`), so nothing leaks from one in-process command
#: to the next. A command of `ENDS_A_HOLD` turns it off: standing in a lane's tree must not make
#: the caller that lane (B900f0b671b). The layer stays `derived`, so `not_the_claimer` applies.
_TREE_RULE: ContextVar[bool] = ContextVar("ddflow_tree_identity_rule", default=True)


def allow_tree_identity(allowed: bool) -> None:
    """Decide, for the rest of this CLI invocation, whether the lane-tree rule applies."""
    _TREE_RULE.set(allowed)


@contextmanager
def tree_identity(command: str) -> Iterator[None]:
    """The lane-tree rule as ``command`` has it, for the calls made inside: one MCP tool call."""
    token = _TREE_RULE.set(command not in ENDS_A_HOLD)
    try:
        yield
    finally:
        _TREE_RULE.reset(token)


def _unfolded_tree_state(repo: Path, cfg: Config | None) -> State | None:
    """The fold the lane-tree rule reads when the caller has none; None when a shard cannot be
    read. That is the command's own finding to report (a hook says "could not run", exit 2):
    naming the caller must not crash before it can."""
    try:
        events = EventLog(repo, "tree-identity", log_cfg=getattr(cfg, "log", None)).read_all()
    except OSError:
        return None
    return fold(events, strict=False)


def _aliased(
    root: Path | str,
    cfg: Config | None,
    who: AgentId,
    state: State | Callable[[], State | None] | None = None,
) -> AgentId:
    """A name the holder of a live lease declared as its alias acts as that holder
    (`identity_alias`); the identity only, never `agent_marker`. ``state`` is the State the
    caller has folded already: the tree-derived name reads its leases instead of folding the log
    a second time (Be23b4ac523, B392062475c). A callable is asked for it only when a lease must
    be read, and None from it means none can be (PP-identity-one-load)."""
    grace = getattr(getattr(cfg, "lease", None), "grace_s", 0) if cfg is not None else 0
    holder = alias_of(root, who.id, grace_s=grace, log_cfg=getattr(cfg, "log", None))
    if holder:
        return AgentId(holder, "alias")
    if who.source != "derived" or cfg is None or not _TREE_RULE.get():
        return who
    repo = cfg.root or Path(root)
    if state is None:
        st = _unfolded_tree_state(repo, cfg)
    else:
        st = state() if callable(state) else state
    if st is None:
        return who  # no lease can be read, so the name stays the derived one
    live = st.active_leases(CLOCK.wall(), grace)
    here = PATHS.calling_dir()
    mine = Path(root).resolve()
    inside: dict[Path, set[str]] = {}  # trees the caller's directory is in
    rooted: dict[Path, set[str]] = {}  # the tree the root it was pointed at IS
    for item, lease in live.items():
        if not lease.worktree or st.items[item].removed or st.items[item].lease_contest:
            continue
        tree = W.load_path(repo, lease.worktree).resolve()
        if _contains(tree, here):
            inside.setdefault(tree, set()).add(lease.holder)
        elif tree == mine:
            rooted.setdefault(tree, set()).add(lease.holder)
    inside, rooted = _own_checkout(here, mine, inside, rooted)
    # The MOST SPECIFIC tree the caller stands in wins; only when the directory is in none of
    # them does the root it was pointed at decide (as before).
    # B1d0b9c62f6: a tree-derived name introduced a third "agent" beside the claim holder.
    # Derive only from ONE unambiguous live tree lease; never award an ambiguous one.
    trees = inside or rooted
    if not trees:
        return who
    holders = trees[max(trees, key=lambda t: len(t.parts))]
    if len(holders) != 1:
        return who
    holder = next(iter(holders))
    # the holder IS the derived name: nobody else's, so the caller stays the derived default
    # (the layer says so to every check that treats a derived name as a shared one)
    return who if holder == who.id else AgentId(holder, "tree")


def _own_checkout(
    here: Path | None, mine: Path, inside: dict[Path, set[str]], rooted: dict[Path, set[str]]
) -> tuple[dict[Path, set[str]], dict[Path, set[str]]]:
    """The candidates that are the checkout the caller stands in. A lease on a tree that merely
    ENCLOSES it (the primary, around the lane worktrees under it) is not that checkout's: a lane
    with no lease yet must not be taken for the control session that holds one. Candidates stay
    untouched when the caller is outside the root, in no git checkout, or there are none."""
    if here is None or not (inside or rooted) or not (here == mine or mine in here.parents):
        return inside, rooted
    top = PATHS.checkout_root(here)
    if top is None:
        return inside, rooted
    return (
        {t: h for t, h in inside.items() if t == top or top in t.parents},
        {t: h for t, h in rooted.items() if t == top},
    )


def _contains(tree: Path, here: Path | None) -> bool:
    """Whether the caller's working directory is the lease's worktree ``tree`` or inside it (a lane
    runs ddflow from its worktree, or a subdirectory, with `--repo` or discovery naming the
    PRIMARY checkout, so the root alone would never match: B-subagent-lane-uses-control-identity)."""
    return here is not None and (tree == here or tree in here.parents)


#: Environment variables an agent harness sets in the shells it runs, so a command it
#: runs is known not to come from a person at their own terminal. Only the ones known
#: for certain: Claude Code exports CLAUDECODE=1. Another harness is recognised by
#: `--agent` or `DDFLOW_AGENT`, which ddflow's own setup has it pass.
HARNESS_MARKERS = ("CLAUDECODE",)


_MCP_CALL: ContextVar[bool] = ContextVar("ddflow_mcp_call", default=False)


@contextmanager
def via_mcp() -> Iterator[None]:
    """Mark the calls made inside as arriving over MCP. The MCP dispatch wraps every tool
    call in it, so who is an agent comes from HOW the call arrived, not from variables a
    server process may not have (fix-agent-identity-over-mcp-in-api)."""
    token = _MCP_CALL.set(True)
    try:
        yield
    finally:
        _MCP_CALL.reset(token)


#: What the CLI resolved for THIS invocation: (name, origin). ``resolved`` when the caller named
#: nobody (the tree-derived default, `[agent].id`, an alias); ``declared`` when a harness above
#: the shell declared it with `ddflow_identify`. ("", "") outside a CLI invocation.
RESOLVED = "resolved"
DECLARED = "declared"
_CLI_SELF: ContextVar[tuple[str, str]] = ContextVar("ddflow_cli_self", default=("", ""))


def note_cli_identity(name: str, origin: str) -> None:
    """The CLI context says who this invocation resolved to WITHOUT being asked (``origin``
    `RESOLVED`) or through a harness's declaration (`DECLARED`); ``name`` "" clears it (the
    caller typed `--agent`).

    A command handed the resolved id as its ``agent`` made a person at their own terminal look
    like an agent that typed `--agent <host>-<repo>-<hash>` and refused them every person-only
    act (B317f564e82). The name alone cannot say whether anybody asked for it, so the one place
    that knows records it and `_marker` reads it: no caller has to pass the right string."""
    _CLI_SELF.set((name, origin) if name else ("", ""))


def _named_marker(requested_agent: str) -> str:
    """Why ``requested_agent`` marks an agent's call, or "" when it is only this invocation's
    own resolved identity, which nobody typed."""
    name, origin = _CLI_SELF.get()
    if requested_agent != name:
        return f"--agent {requested_agent}"
    if origin == DECLARED:
        return (
            f"identity {requested_agent}, declared with ddflow_identify by an agent harness "
            "that is a parent process of this shell; no --agent was typed, and that harness "
            "withdraws it with ddflow_identify without a name"
        )
    return ""


@lru_cache(maxsize=8)  # a parent's start environment never changes
def _marked_above(me: int, parent: int, top: int) -> str:
    if me == top:
        return ""
    found = PROC.marked_ancestor(parent, ("DDFLOW_AGENT", *HARNESS_MARKERS), top=top)
    if not found:
        return ""
    return (
        f"{found[1]} is set in a parent process (pid {found[0]}): a shell whose own markers were "
        "removed is still an agent's"
    )


def _ancestor_marker() -> str:
    """Why a marker-free process is still an agent's: a process above it carries a marker, which
    ``env -i`` or ``unset`` cannot take away (operator, Qd56fd8b120). The attribute of ``sys`` that
    bounds the walk is set by the test suite's code alone; no environment or file moves it."""
    top = getattr(sys, "_ddflow_ancestry_top", 0)
    return _marked_above(PROC.current_pid(), PROC.parent_pid(), top)


def _marker(requested_agent: str) -> str:
    if requested_agent and (why := _named_marker(requested_agent)):
        return why
    if os.environ.get("DDFLOW_AGENT"):
        return f"DDFLOW_AGENT={os.environ['DDFLOW_AGENT']}"
    for var in HARNESS_MARKERS:
        if os.environ.get(var):
            return f"{var} is set (an agent harness's shell)"
    if why := _ancestor_marker():
        return why
    # Last: the more specific marker names the agent; this is the one that cannot be unset.
    return "the MCP surface" if _MCP_CALL.get() else ""


#: Whether this CLI invocation gave `--approval`, with any value (`note_approval_route`).
_APPROVAL_ROUTE: ContextVar[bool] = ContextVar("ddflow_approval_route", default=False)


def note_approval_route(given: bool) -> None:
    """The CLI says whether this invocation gave ``--approval``. That is an agent's route
    (ask a person, or spend their answer), never a person's own act: a call that gives it is judged
    as an agent's, so ``--approval request`` only ever files a request. Without this a process with
    no marker (``env -i``) was taken for a person, the flag was dropped and the act was GRANTED
    (B-approve-request-grants-without-marker)."""
    _APPROVAL_ROUTE.set(given)


def _route_marker() -> str:
    return "--approval was given (an agent's route)" if _APPROVAL_ROUTE.get() else ""


def agent_marker(requested_agent: str = "") -> str:
    """Why this invocation is not the operator's, or ``""`` when nothing says so. In order: a given
    ``--approval`` (`note_approval_route`), then a token, then the markers.

    A verified token decides next, whatever else is set: its role is the operator's or it is
    not. Without one: an explicit `--agent`, `DDFLOW_AGENT`, or a harness's own marker. A person
    at their own terminal sets none of them; a shell that unsets all three is still an agent's
    when a parent process carries a marker (`_ancestor_marker`). What is left (a process detached
    from the agent's tree) is stopped only by `[agent].require_operator_token`.
    """
    if route := _route_marker():
        return route
    if (proof := _CREDENTIAL.get()) is not None:
        return "" if proof.operator else f"token {proof.name}, role {proof.role}"
    if why := _marker(requested_agent):
        return why
    return "no operator token presented" if _PROOF_REQUIRED.get() else ""


def lacks_only_proof(requested_agent: str = "") -> bool:
    """`agent_marker` refuses this call for the missing operator token alone: no marker says
    it is an agent's, so it may mint the first operator token."""
    return (
        _CREDENTIAL.get() is None
        and _PROOF_REQUIRED.get()
        and not (_route_marker() or _marker(requested_agent))
    )


def is_agent(requested_agent: str = "", via_mcp: bool = False) -> str:
    """Why this call is an agent's, or "" for a person at a terminal. The MCP surface is
    always an agent unless a token says otherwise; a CLI call is one under `--agent`,
    `DDFLOW_AGENT` or a harness's marker (the rule ``reviewers approve`` and the export
    enable use)."""
    if via_mcp and _CREDENTIAL.get() is None:
        return "the MCP surface"
    return agent_marker(requested_agent)  # marker: MCP call too


#: The name the caller of THIS CLI invocation typed (`--agent`), or its harness declared.
_CLI_ASKED: ContextVar[str] = ContextVar("ddflow_cli_asked", default="")


def _env_not_theirs(
    cfg: Config, below: Mapping[str, tuple[Any, str]], env: Mapping[str, str] | None
) -> list[str]:
    """The environment values that may not stand (`config._env`): none for a person, for an agent
    those that loosen a person-only setting. The caller is an agent as `agent_marker` tells it; an
    ``env`` a caller passed instead of this process's own is asked for its markers alone."""
    if env is None:
        agent = agent_marker(_CLI_ASKED.get())
    else:
        agent = next((v for v in ("DDFLOW_AGENT", *HARNESS_MARKERS) if env.get(v)), "")
    return loosened(cfg, below) if agent else []


env_judged_by(_env_not_theirs)


def bind(cfg: Config, who: AgentId, *, cli_asked: str | None = None) -> None:
    """Record the resolved identity on ``cfg`` (value and the layer that won), as one
    invocation's fact that every surface must agree on. ``cli_asked``: given by the CLI context
    alone, the name its caller asked for ("" for nobody), which says whether the resolved id
    is anybody's request (`note_cli_identity`). The layer cannot say it: a typed `--agent`
    that is a live alias resolves under the layer ``alias``, and is an agent's all the same.
    """
    if cli_asked is not None:
        _CLI_ASKED.set(cli_asked)
        settle_env(cfg)  # loaded before a typed `--agent` was known
        if who.source == "ddflow_identify":
            note_cli_identity(who.id, DECLARED)
        else:
            note_cli_identity("" if cli_asked else who.id, RESOLVED)
    if who.id != cfg.agent.id:
        cfg.agent.id = who.id
        cfg.sources["agent.id"] = who.source


def open_log(
    root: Path | str,
    cfg: Config,
    declared: str = "",
    *,
    lock_timeout_s: float | None = None,
    bind_cfg: bool = False,
    state: State | None = None,
) -> tuple[EventLog, AgentId]:
    """Resolve the identity and open the log as that agent; also returns the answer. ``bind_cfg`` also writes the
    answer back into ``cfg`` (see :func:`bind`); ``lock_timeout_s`` defaults to
    ``[lease].acquire_timeout_s`` (a hook passes a shorter wait). ``state`` is a State the caller
    folded already, which a tree-derived identity reads its leases from (see `_aliased`)."""
    who = resolve(root, cfg, declared, state=state)
    if bind_cfg:
        bind(cfg, who)
    log = EventLog(
        root,
        who.id,
        lock_timeout_s=cfg.lease.acquire_timeout_s if lock_timeout_s is None else lock_timeout_s,
        log_cfg=cfg.log,
    )
    return log, who


def _pre_upgrade(cfg: Config, st: State, bare: str, since: float) -> list[str]:
    live = st.active_leases(time.time(), cfg.lease.grace_s)
    return sorted(
        i
        for i, lease in live.items()
        if lease.holder == bare
        and lease.acquired_at < since
        and lease.worktree
        and lease.branch
        and not st.items[i].removed
        and not st.items[i].lease_contest
    )


def _tree_is_here(root: Path, lease: Lease, trees: list[dict[str, str]]) -> bool:
    path = W.load_path(root, lease.worktree).resolve()
    return any(
        Path(t.get("worktree", "")).resolve() == path
        and t.get("branch") == f"refs/heads/{lease.branch}"
        for t in trees
    )


def rehome_pre_upgrade_leases(log: EventLog, cfg: Config, st: State, layer: str) -> list[str]:
    """Move this clone's pre-upgrade leases to its suffixed id. Returns the item ids moved.

    Only for a DERIVED identity: an explicit, env or config name is never suffixed, so
    it has no bare predecessor. Checked against the fold the caller already has, so the
    common case -- nothing to move -- costs one pass over the live leases and no lock.
    """
    if layer != "derived":
        return []
    me = log.agent_id
    bare = bare_agent_id(log.root)
    since = clone_suffix_since(log.root)
    if me == bare or not since or not _pre_upgrade(cfg, st, bare, since):
        return []
    with transaction_state(log) as now_st:
        # Decided again under the lock: a sibling process may have moved them already.
        trees = W.list_worktrees(log.root)
        moved = [
            i
            for i in _pre_upgrade(cfg, now_st, bare, since)
            if _tree_is_here(log.root, now_st.items[i].lease, trees)  # type: ignore[arg-type]
        ]
        now = time.time()
        for item_id in moved:
            it = now_st.items[item_id]
            lease = it.lease
            assert lease is not None
            why = f"re-homed from {bare} to {me}: the B190 per-clone id upgrade"
            L.transfer(log, item_id, lease, to=me, note=why, kind=it.kind, now=now)
    # Outside the lock, as `leases.release` does: the remote claim ref moves with the
    # lease, or it kept naming the bare id and the new holder could not renew it
    # (Bd45d1ad60e). Best effort: a ref not moved lapses at its expiry.
    for item_id in moved:
        L.settle_remote(log, cfg, item_id, dropped=[bare], kept=me)
    return moved
