"""The shared kernel every command surface needs: exit codes, `Ctx`, tiny helpers.

Extracted so that command modules can import it WITHOUT importing `cli`. That matters
more than tidiness: `surfaces/` may import `surfaces/`, which the layer check permits
by design, so a command module reaching back up to `cli` for `Ctx` would recreate the
module-level cycle `test_no_module_level_import_cycles` was written to forbid — and
`cli.py` grew to 4,314 lines partly because there was nowhere else for this to live.

Nothing here decides anything. `Ctx` resolves the repo, the config, the log, the store
and the gate set once per invocation; the rest are three-line conveniences that were
otherwise copied. Policy belongs in `services/`, and the answer a command returns
belongs in `api/`.
"""

from __future__ import annotations

import argparse
import importlib
import os
import sys
import textwrap
from pathlib import Path
from typing import Any

from ..api import identity as ID
from ..api import surf_context as surf
from ..api._base import first_load, folded, forget_first_load, missing_item_hint
from ..api.harness import HR
from ..config import Config, csv_list
from ..core.ids import auto_id
from ..core.outcome import (  # noqa: F401  (the commands import these from here)
    FAIL,
    NOTHING,
    OK,
    REFUSED,
)
from ..core.plain import plain
from ..infra import harness_identity
from ..infra import worktree as W
from ..infra.log import EventLog
from ..infra.store import Store
from . import projectkinds as PK
from .registry import parsed_path
from .render import emit_json

#: Splitting into one piece is a rename, not a split.
_MIN_SPLIT_PARTS = 2
UNAVAILABLE_EXIT = NOTHING

#: Re-exported from `infra/worktree.py`, which is where the functions that RETURN it
#: live. The api layer needs the same constant and may not import a surface.
GIT_REFUSED = W.GIT_REFUSED


#: The commands that end the CALLER'S hold (`abandon` ends the item, whoever asks). Standing in a
#: lane's tree names the holder for every other command; for these the caller keeps the
#: tree-derived identity, which holds nothing.
_ENDS_A_HOLD = frozenset({("stop",), ("pause",), ("release",)})


def _may_need_no_name(args: argparse.Namespace) -> bool:
    """The pre-tool hook runs before every tool call of an agent, and most calls are allowed
    without asking who makes them: it names its caller only for a lease check or a refusal."""
    return parsed_path(args)[:1] == ("hooks",) and getattr(args, "hook_event", "") == "pre_tool"


class _UnnamedLog(EventLog):
    """The log of a caller not named yet: asked who writes, it resolves the caller first."""

    def __init__(self, ctx: Ctx) -> None:
        super().__init__(
            ctx.repo, lock_timeout_s=ctx.cfg.lease.acquire_timeout_s, log_cfg=ctx.cfg.log
        )
        self._ctx = ctx

    @property
    def unnamed(self) -> bool:
        return self._ctx.unnamed

    @property
    def agent_id(self) -> str:
        return self._ctx.identity.id


class Ctx:
    """Everything a command needs, resolved once."""

    def __init__(self, args: argparse.Namespace) -> None:
        start = Path(args.repo or os.environ.get("DDFLOW_REPO") or Path.cwd())
        #: WHERE THE CALLER IS, before resolution to the primary. `self.repo` is
        #: deliberately the primary checkout -- that is what makes every worktree share
        #: one event log -- but resolving loses the one fact `claim` needs to avoid
        #: building a rival worktree: whether the caller was already standing in one.
        self._start = start
        self._where: Path | None = None
        #: The identity whose working tree the caller stands in, when it is not the
        #: caller's own -- see `called_from`. Known once `called_from` has been read.
        self.tree_owner = ""
        try:
            self.repo = W.repo_root(start)
        except W.GitError:
            self.repo = start.resolve()
        self.cfg = Config.load(self.repo)
        if why := PK.declare(self.repo):
            print(f"ddflow: {why}", file=sys.stderr)
        # `DDFLOW_AGENT` is the short alias documented in server.json and used by MCP
        # clients and the git hook, which run in an environment where passing `--agent`
        # is not possible. It was documented before it was read -- and a dead env var
        # in a published manifest is worse than an undocumented one, because operators
        # set it and nothing happens.
        # One encoding of the precedence, shared with the typed MCP path. Two copies
        # drifted the moment the second path existed: `api._load` built its log with
        # `EventLog(repo, "")`, which reads neither the env var nor the config, so the
        # two surfaces wrote the same connection's events under different identities.
        #: What the caller EXPLICITLY asked for, "" when it asked for nothing. Kept
        #: separate from the resolved id because passing the resolved value back into
        #: `ID.resolve` makes it look explicit — which is how `config --explain`
        #: came to report `[explicit]` for an identity nobody had set anywhere.
        self.requested_agent = args.agent or ""
        harness = ""
        if not self.requested_agent and not os.environ.get("DDFLOW_AGENT"):
            # What this agent declared with `ddflow_identify`: its shell is a different
            # process from its MCP connection, and deriving here split one agent's
            # claim and heartbeat across two names (Bfad021e8d9). A declaration, so it
            # rides in `requested_agent`: the api calls re-resolve from that, and
            # leaving it out would split them again.

            harness = self.requested_agent = harness_identity.declared(
                self.repo, scope=HR.session_fingerprint(os.environ)
            )
        # Before the identity: a presented token IS the identity (P-remote.auth). `api.auth`
        # is imported only when there is a token to read or a proof to demand. A proof a server
        # bound for this request (`identity.with_credential`) stands: nothing here clears it.
        if ID.token_presented() or self.cfg.agent.require_operator_token:
            importlib.import_module("ddflow.api.auth").bind_env(
                self.repo, self.cfg, parsed_path(args)
            )
        # An unnamed process in a lane's tree acts as the lane for most commands
        # (B-subagent-lane-uses-control-identity) but never ENDS its hold: a reviewer or a hook
        # obeying "before ending: ddflow stop" must leave a live claim alone (B900f0b671b).
        ID.allow_tree_identity(parsed_path(args)[:1] not in _ENDS_A_HOLD)
        forget_first_load()
        ID.when_resolved(self.repo, None)
        self._harness = bool(harness)
        self._identity: ID.AgentId | None = None
        if _may_need_no_name(args) and ID.reads_the_log(self.cfg, self.repo, self.requested_agent):
            ID.when_resolved(self.repo, self._named)
            self.log: EventLog = _UnnamedLog(self)
        else:
            self.log = EventLog(
                self.repo,
                self.identity.id,
                lock_timeout_s=self.cfg.lease.acquire_timeout_s,
                log_cfg=self.cfg.log,
            )
        self.store = Store(self.repo, self.cfg)
        self.gates = surf.load_gates(self.repo, self.cfg)
        self.json = bool(getattr(args, "json", False))

    @property
    def unnamed(self) -> bool:
        """Whether nobody has asked yet who the caller is, and asking would load the log."""
        return self._identity is None

    @property
    def identity(self) -> ID.AgentId:
        """Who the caller is and which layer said so. Kept for `ddflow identify`: `bind` rewrites
        `cfg.agent.id`, so resolving again would report the config layer for every identity."""
        if self._identity is None:
            root = self.cfg.root or self.repo
            self._named(
                ID.resolve(
                    self.repo, self.cfg, self.requested_agent,
                    state=lambda: first_load(root, self.cfg),
                )
            )  # fmt: skip
        assert self._identity is not None
        return self._identity

    def _named(self, who: ID.AgentId) -> None:
        """Record the answer, once: the first one stands for the whole invocation."""
        if self._identity is not None:
            return
        self._identity = ID.AgentId(who.id, "ddflow_identify" if self._harness else who.source)
        # `cli_asked`: what the caller asked for, so `agent_marker` does not read an id nobody
        # asked for as a typed `--agent` (B317f564e82) and names a harness's declaration as one.
        ID.bind(self.cfg, self._identity, cli_asked=self.requested_agent)

    @property
    def called_from(self) -> Path:
        """Where the caller stands, for the commands that resolve an item's work from it
        (claim's adoption; gate run/record, merge, review, tests, precommit, heartbeat
        for an item without a tree of its own).

        Unless it is a linked tree ANOTHER identity is working in: a subagent's shell in
        its parent's harness tree is not standing in its own work, and answering from
        there bound its item to the parent's tree, ran the parent's tree as its gate and
        landed the parent's branch as its merge (B11e4c5a185). Then the primary -- where
        the item, not the caller's location, decides. Read lazily: it reads the log.
        """
        if self._where is None:
            self.tree_owner = surf.foreign_tree_owner(
                self.repo, self._start, self.log.agent_id, self.log.read_all()
            )
            self._where = self.repo if self.tree_owner else self._start
        return self._where

    def state(self):
        return folded(self.log)

    def out(self, human: str, data: Any = None) -> None:
        if self.json:
            emit_json(_plain(data if data is not None else {"message": human}))
        else:
            print(human)


#: Re-exported. The recursive converter lives in `core/plain.py` — the api layer needs
#: it too and cannot import a surface, and three copies was two too many.
_plain = plain


def _csv(v: str | None) -> list[str]:
    """`config.csv_list` — one parser for the comma-separated notation, not two."""

    return csv_list(v)


#: Re-exported, not reimplemented. The `api` layer needs the same generator and may
#: not import a surface to get it, so the function moved down to `core/ids.py` and this
#: name stays for the command modules that already call it.
_auto_id = auto_id


def _wrap(text: str, width: int) -> list[str]:
    """Reflow a config knob's documentation to a column. Here rather than in `cli` because
    `commands/setup.py` renders `config --explain` and may not import the surface it was
    extracted out of."""

    return textwrap.wrap(" ".join(text.split()), width)


# -- commands --------------------------------------------------------------------------


def _require_item(c: Ctx, item_id: str, st=None):
    """The item, or ``None`` after reporting why — the one place that says so.

    `no such item` was written eleven times in this module and twice more, differently,
    in `services.gates` and `services.leases`. Eleven copies of a two-line check is
    eleven chances for one to forget `removed`, which is exactly what a caller acting
    on a removed item does not expect: the item folds, so `.get()` finds it, and only
    the flag says it is gone.
    """
    st = st if st is not None else c.state()
    it = st.items.get(item_id)
    if it is None or it.removed:
        gone = " (it was removed from the queue)" if it is not None else ""
        print(missing_item_hint(f"no such item {item_id!r}{gone}", c.repo), file=sys.stderr)
        return None
    return it
