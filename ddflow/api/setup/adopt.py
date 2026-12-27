"""Adopt ddflow into a project: drivers, the agent rules sections, the hook.

The files are written into the tree ``called_from`` stands in: a linked worktree's own
checkout, committed through its branch, never the shared primary.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ...config import csv_list
from ...core import outcome as O
from ...core.events import SkewRefused
from ...infra import worktree as W
from ...services import file_consent as FC
from ...services import harness_suspend as HS
from ...services import help as H
from ...services import pins_merge as PM
from ...services.adopt import (
    AGENT_TARGETS,
    Refused,
    adopt,
    adopted_agents,
    init_files,
    refresh_docs,
)
from ...services.prompts import TemplateError
from ...views import human
from ...views import human as _human
from .._base import _load
from .companions import _scan


def help_topic(
    repo: Path, *, topic: str = "", tools: dict | None = None, agent: str = ""
) -> O.Outcome:
    """What this is, what it can do, and what the workflow is.

    `tools` is handed IN by the surface: `services/` sits below `surfaces/`, so the help
    renderer may not reach up for the tool registry, and the generated capability inventory
    must come from the LIVE table rather than a hand-kept second copy.
    """

    try:
        text = H.render_topic(topic, repo) if topic else H.render_index(repo, tools=tools or {})
    except TemplateError as exc:
        return O.failed("help", str(exc), topic=topic or "index", text="", topics=list(H.TOPICS))
    return O.ok("help", topic=topic or "index", text=text, topics=list(H.TOPICS))


def init_project(repo: Path, *, agent: str = "", called_from: Path | None = None) -> O.Outcome:
    """`ddflow init`: create `.ddflow/` and the repository files that keep its log safe.

    The same `services.adopt.init_files` that `setup` runs as its first step, so `init`,
    `adopt` and `ddflow_setup` cannot disagree about what an initialised project is.
    """

    del agent  # identity is not needed to create files; accepted for surface symmetry
    tree = files_tree(repo, called_from)  # committed files: the caller's tree, as `setup`
    actions = init_files(tree)
    d = tree / ".ddflow"
    return O.ok("init", actions=actions, root=str(d), config=str(d / "config.toml"), tree=str(tree))


@dataclass
class Adoption:
    """What `setup` writes, and for whom."""

    agents: str = ""
    docs: str = "docs/ddflow"
    launch: str = ""
    image: str = ""
    #: Rewrite only the driver docs and the rules blocks (`services.adopt.refresh_docs`).
    refresh_docs: bool = False
    #: Preview what `refresh_docs` would write, without writing anything (a diff mode).
    plan: bool = False
    #: A new directory ddflow made itself (`harness record --prepare`): no file in it is shared.
    scratch: bool = False


#: Where `adopt` writes the files meant to be COMMITTED: the caller's own tree. The one
#: resolver every writer of a tracked file shares (`infra.worktree.files_tree`).
files_tree = W.files_tree


def _suspension(cfg, asked: list[str]) -> tuple[list[str], list[str], list[str]]:
    """`(agents to adopt, suspended ids, notes)` for the names asked (default: every agent).

    A name that is no harness stays in `agents`, so `adopt` refuses it as before."""
    off = sorted(HS.suspended_ids(cfg) & set(AGENT_TARGETS))
    agents = [a for a in (asked or list(AGENT_TARGETS)) if a not in off]
    return agents, off, HS.notes(sorted(set(off) & set(asked or AGENT_TARGETS)))


def _refresh(tree: Path, plan: Adoption, off: list[str]) -> list[str]:
    """The docs refresh, leaving suspended agents' files as they are and saying so where one
    was adopted before."""
    actions = refresh_docs(tree, docs_dir=plan.docs, plan=plan.plan, skip_agents=off)
    return actions + HS.notes(sorted(set(off) & set(adopted_agents(tree, docs_dir=plan.docs))))


def _refresh_outcome(
    repo: Path, tree: Path, plan: Adoption, off: list[str], agent: str
) -> O.Outcome:
    """`setup` with `refresh_docs`: the documents, or a refusal with nothing written."""
    # Documents only: no init files, hooks, MCP launches or command files, and no
    # companion scan. Into the caller's tree like every committed file.
    files = [] if plan.plan else FC.refresh_files(tree, plan.docs, off)
    consent = FC.begin(repo, tree, files, agent)
    if consent.why:
        return O.refused("setup", consent.why, actions=[], agents=[], text="")
    try:
        actions = _refresh(tree, plan, off) + consent.record()
    except ValueError as exc:
        return O.failed("setup", str(exc), actions=[], agents=[], text="")

    data = {
        "actions": actions,
        "agents": adopted_agents(tree, docs_dir=plan.docs),
        "tree": str(tree),
        "refresh_docs": True,
        "companions_ready": [],
        "companions_absent": [],
        "text": "",
    }
    refused = [a for a in actions if isinstance(a, Refused)]
    # A file a NEWER ddflow wrote is refused (exit 3, "upgrade ddflow to >= X"); the
    # rest was still refreshed, so the actions are reported in full.
    out = O.refused("setup", "; ".join(refused), **data) if refused else O.ok("setup", **data)

    out.data["text"] = _human.render(out)
    return out


def _empty(tree: Path) -> bool:
    """Nothing in ``tree`` but git's directory and ddflow's own."""
    return not {p.name for p in tree.iterdir()} - {".git", ".ddflow"}


def _nothing_to_adopt(tree: Path, paused: list[str]) -> O.Outcome:
    """Only suspended agents were named: there is nothing to adopt, so nothing is written."""
    data = {
        "actions": paused,
        "agents": [],
        "tree": str(tree),
        "companions_ready": [],
        "companions_absent": [],
        "text": "",
    }
    out = O.ok("setup", **data)
    out.data["text"] = human.render(out)
    return out


def setup(
    repo: Path,
    plan: Adoption | None = None,
    *,
    agent: str = "",
    called_from: Path | None = None,
) -> O.Outcome:
    """Adopt ddflow into a project: drivers, the agent rules sections, the hook.

    The files are written into the tree `called_from` stands in (`files_tree`): a linked
    worktree's own checkout, committed through its branch, never the shared primary.
    Without `called_from` they go to `repo`.

    Names the companion gap at adoption time. A project that adopts ddflow and stops has a
    `standards` gate with nothing behind it and a `rules` gate reading no memory — and
    because an agent gate passes on an assertion, that gap is invisible in exactly the way
    this design exists to prevent. Detection only; nothing is installed, because fetching
    and running code on someone's machine is not a thing a work-queue tool gets to do.
    """

    plan = plan or Adoption()
    log, cfg, _st = _load(repo, agent)
    try:
        # An older ddflow must not rewrite what a newer one wrote (the managed blocks and
        # driver docs are tracked files, so the log's skew guard has to cover them too).
        log.check_skew()
    except SkewRefused as exc:
        return O.refused("setup", str(exc), actions=[], agents=[], text="")
    # A SUSPENDED harness is not in "every agent", and naming one writes nothing: a note
    # says so instead (`[harness].suspended`, ZC-suspend). A name that is no harness stays
    # in the list so `adopt` refuses it as before.
    asked = csv_list(plan.agents)
    agents, off, paused = _suspension(cfg, asked)
    tree = files_tree(repo, called_from)
    if plan.refresh_docs:
        return _refresh_outcome(repo, tree, plan, off, agent)
    if asked and not agents:
        return _nothing_to_adopt(tree, paused)
    hooks_too = cfg.enforce.install_hooks_on_setup
    files = [] if plan.scratch and _empty(tree) else FC.adopt_files(tree, agents, hooks=hooks_too)
    consent = FC.begin(repo, tree, files, agent)
    if consent.why:  # before the first write: nothing is half adopted
        return O.refused("setup", consent.why, actions=[], agents=[], text="")
    try:
        actions = adopt(
            tree,
            agents,
            docs_dir=plan.docs,
            install_hooks=hooks_too,
            launch=plan.launch,
            image=plan.image,
        )
    except ValueError as exc:
        return O.failed("setup", str(exc), actions=[], agents=agents, text="")
    actions = paused + actions + consent.record()
    # A project that lists pin recipes gets the merge driver and post-merge hook that
    # regenerate its pin files (DX-pins-regenerate); one without recipes is untouched.
    try:
        actions += PM.install(tree, cfg)
    except (OSError, RuntimeError) as exc:
        actions.append(
            f"pin merge driver NOT installed ({exc}); `ddflow pins regenerate --install`"
        )

    statuses = _scan(repo)
    if isinstance(statuses, O.Outcome):
        return statuses
    ready, absent = [], []
    for st in statuses:
        if not st.is_gap:
            continue
        (ready if st.state == "installed" else absent).append(st.companion.id)

    data = {
        "actions": actions,
        "agents": agents,
        "tree": str(tree),
        "companions_ready": ready,
        "companions_absent": absent,
        "text": "",
    }
    refused = [a for a in actions if isinstance(a, Refused)]
    if refused:
        # Everything else was still written, so the actions are reported in full; but a
        # step the operator must finish by hand is not "adopted", and the exit code is
        # what a script or an agent reads.
        out = O.failed("setup", "; ".join(refused), **data)
    else:
        out = O.ok("setup", **data)
    out.data["text"] = human.render(out)
    return out
