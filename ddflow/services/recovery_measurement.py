"""Merge/completion measurements used by the lease recovery scan.

The public names remain re-exported by :mod:`ddflow.services.leases.recovery`;
this module keeps that scan below the small-file ceiling without changing them.
"""

from __future__ import annotations

import importlib
from pathlib import Path

from ..config import Config
from ..core.model import IMPORTED_MODEL, Item, State
from ..infra.gitbatch import RepoFacts
from .leases.model import Recovery


def open_session_model(st: State, agent: str) -> str:
    """The model ``agent`` last declared, on any of its sessions, OPEN or ENDED, or "".

    Only this agent's: another agent's session names another author, and borrowing its
    model would judge reviewer independence against the wrong family. A session names an
    agent, not an item. The declaration is the record, not its liveness (the driver's
    close step ends a session, and a completion afterwards must still see the model).
    The newest session (by started_at) that speaks about the author wins: the sessions
    hooks open on every call say nothing (`core.records.names_no_author`, B14b9e58413),
    a later one started by hand without a model makes the author unknown. One definition,
    shared by `complete`, review dispatch, `gate record`'s author-family vet and what
    `recover` advises.
    """
    own = [
        s
        for s in st.sessions.values()
        if s.agent == agent and s.model != IMPORTED_MODEL and (s.model or s.speaks)
    ]
    return max(own, key=lambda s: s.started_at).model if own else ""


#: How many of `complete`'s refusals the recovery advice names before it counts the rest.
_SHOWN_BLOCKERS = 3


def _landed_on_base(repo: Path, cfg: Config, it: Item, facts: RepoFacts | None = None) -> str:
    """The commit `merge` recorded when it is reachable from the base branch, else "".
    Checked against git, not the log: a recorded merge on a branch since rewound is not
    "on main"."""
    sha = it.merged_sha
    if it.gate_outcome("merge") != "passed" or not sha:
        return ""
    facts = facts or RepoFacts(repo)
    return sha if facts.on_base(sha, facts.base(cfg.worktree.base_ref)) else ""


def _note_landed(
    rec: Recovery,
    it: Item,
    state: State,
    cfg: Config,
    repo: Path,
    facts: RepoFacts | None = None,
    budget=None,
    cache: dict | None = None,
    shown_blockers: int | None = None,
) -> None:
    """An item whose merge gate is done and whose commit is on the base, with nothing left in
    its tree, needs COMPLETING, not releasing (Ba2eff5726b): `release` only returned it to the
    queue to be claimed and merged again. Says what `complete` still wants, if anything."""
    shown = _SHOWN_BLOCKERS if shown_blockers is None else shown_blockers
    if rec.salvageable is not False or rec.adopted or it.terminal:
        return  # a finished item is owed nothing: `complete` would record it twice
    sha = _landed_on_base(repo, cfg, it, facts)
    if not sha:
        return
    if budget is not None and not budget.take_verdict():
        # A read-only view does not weigh the completion (dozens of git calls per item):
        # it says the item is merged and where the full answer is.
        rec.advice = (
            f"merged to the base ({sha[:9]}, merge gate passed); nothing left to salvage. "
            f"Finish it: `ddflow complete {it.id} --model <author model>`; "
            "`ddflow recover` says what `complete` still wants."
        )
        return
    # Resolved at call time: completion imports the gate stack, which imports this module
    # (a module-level import is a cycle; a deferred `import` statement is a ratchet breach).
    CM = importlib.import_module(".completion", package=__package__)

    # The author named for the item (`merge`/`complete --model`), else the holder's own model
    # standing in for it (`complete` judges reviewer independence against the author); whoever
    # completes may not be the holder, so the advice says to pass `--model`.
    model = it.author_model or open_session_model(state, rec.holder)
    v = CM.verdict(state, cfg, it.id, repo=repo, model=model, cache=cache)
    head = f"merged to the base ({sha[:9]}, merge gate passed); nothing left to salvage. "
    if v.may_complete:
        rec.advice = (
            head
            + f"Finish it: `ddflow complete {it.id} --model <author model>`"
            + (" (it also clears the lease)." if rec.kind == "expired_lease" else ".")
            + " (An advisory read: `complete` also runs the phase-suite and review checks.)"
        )
    else:
        rec.advice = (
            head
            + f"`ddflow complete {it.id}` is refused for now: "
            + "; ".join(b.split("\n")[0][:200] for b in v.blockers[:shown])
            + (f" (+{len(v.blockers) - shown} more)" if len(v.blockers) > shown else "")
            + f". Settle what `ddflow gate status {it.id}` shows, then "
            + f"`ddflow complete {it.id} --model <author model>`."
        )
