"""`ddflow help` — what this is, what it can do, and what the workflow is.

An agent connecting over MCP gets 58 tool descriptions and a state-aware handshake.
Neither answers "what IS this, and how am I supposed to use it": a tool description
explains one tool to someone who already chose it, and the handshake explains this
repository right now. A person typing `ddflow` for the first time got an argparse
list of 43 subcommands in alphabetical order.

**Hybrid on purpose.** The narrative lives in templates under `templates/prompts/help/`,
so an operator can rewrite any of it without touching code — the same precedence every
other template has, `.ddflow/prompts/help/<topic>.md` beating the shipped default. The
**inventory is generated** from the live registries, because a hand-kept command list in
a second place is the documentation-drift class and this project has already paid for
it twice.

What keeps the prose honest is `tests/test_help.py`: every command a topic names must
exist, and every topic the index offers must resolve. A help page that recommends a flag
that was renamed is worse than no help page — the reader who finds nothing reads the
code, and the reader who finds a wrong answer trusts it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path

from ..core import record_fields as RF
from .overlay import OverlayError, OverlayLoader
from .prompts import Template, TemplateError, builtin_dir, render

#: topic -> the one line the index prints beside it. The keys ARE the valid topics;
#: `tests/test_help.py` asserts each has a shipped file and that the index lists them
#: all, so adding a topic here without writing it fails loudly rather than 404s later.
TOPICS: dict[str, str] = {
    "manual": "the full workflow the MCP charter summarises: reporting, review rules, companion tools",
    "workflow": "the loop: pick work, claim it, satisfy its gates, land it",
    "import": "adopting a project that already has history",
    "onboard": "onboarding an existing project: each stage, what it proposes, what --apply does",
    "gates": "what a gate is, which are agent gates, and proving one can fail",
    "parallel": "several agents at once: worktrees, leases, conflict refusal",
    "memory": "what the project remembers, and how to ask it",
    "recovery": "crashes, salvage, and rebuilding from the log",
    "config": "knobs, where they live, and how to change them",
    "customise": "changing the workflow itself: pipelines, gates, prompts",
    "cli": "driving it from a terminal, a Makefile or CI, with no agent at all",
    "completion": "shell TAB completion for commands, options, values and ids (bash, zsh, fish)",
    "mcp": "driving it as an MCP server, and what to put in AGENTS.md / CLAUDE.md",
    "tasks": "MCP Tasks: long calls answered with a task handle a client polls, and how to turn them on",
    "export": "project documents (roadmap, bugs, status, log, ...) generated from the log",
    "verify": "checking that a done task is really done, and what to do when it is not",
    "constellation": "the manifest of sibling projects: members with remote, role and trust",
    "lanes": "which agents are working, their state, their brief, and what to do next",
    "lane-owner": "which control session owns each lane, orphans after a restart, adopting and fencing",
    "parking": "a lane that loses its lease keeps its work: lanes parked, park, discard and the restore conditions",
    "lane-pty": "a pty supervisor that holds a lane's terminal so it outlives its control agent: start, attach, send, stop",
    "lane-io-log": "what a launched lane was told and said, kept in its work directory: reading it after a restart",
    "metrics": "cycle time, review rounds, waits, forecast and retro, derived from the log",
    "viewers": "list and show: tasks, phases, bugs, research, sessions and the log, on CLI and MCP",
    "update": "ddflow update: the same edit operations on every record kind, from one catalogue",
    "upgrade": "newer releases, upgrading it and the project, watching and resuming an upgrade",
    "hooks": "what the commit and harness hooks enforce, and who refreshes them on upgrade",
    "tokens": "keeping a session's prompt cache warm: stable input, idleCompaction, the cache line",
    "roadmap_review": "the queue reviewing itself: weekly mechanical fixes under a snapshot, proposals, agent reviews",
}

#: Tool-name prefix -> the group it is printed under. Ordered: the first match wins, so
#: `ddflow_gate_verify` lands in Gates rather than in Health via a later prefix.
#:
#: Explicit rather than derived, and guarded rather than trusted: a tool matching no
#: prefix falls into "unmapped", and a test fails while that set is non-empty. A new
#: capability therefore has to be CLASSIFIED, instead of quietly vanishing from the
#: inventory that is supposed to be complete.
_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    # `identify` is here rather than under "Doing the work" because it belongs to the
    # same one-time arming step as the rest: it is the thing you do BEFORE the first
    # call that writes, and grouping it with the work would bury it under the commands
    # whose attribution depends on it.
    (
        "Setting up",
        (
            "setup",
            "configure",
            "companions",
            "precommit",
            "hooks",
            "prompts",
            "adopt",
            "identify",
            "onboard",
            "rule",
            "constellation",
        ),
    ),
    ("The rules this project runs by", ("workflow", "flow")),
    (
        "Shaping the work",
        (
            "phase",
            "task",
            "split",
            "update",
            "correct",
            "resolve",
            "remove",
            "import",
            "external",
        ),
    ),
    (
        "Doing the work",
        (
            "next",
            "claim",
            "heartbeat",
            "release",
            "pause",
            "stop",
            "wait",
            "complete",
            "block",
            "unblock",
            "abandon",
            "job",
        ),
    ),
    ("Gates and review", ("gate", "review", "reviewers", "pins", "tests", "ci")),
    ("Landing it", ("merge", "queue", "pr", "version", "promote", "cleanup")),
    (
        "What the project remembers",
        (
            "recall",
            "similar",
            "dupes",
            "link",
            "memory",
            "lesson",
            "decision",
            "research",
            "bug",
            "session",
            "record",
        ),
    ),
    (
        "Looking at it",
        (
            "lanes",
            "health",
            "vigil",
            "metrics",
            "docs",
            "board",
            "show",
            "status",
            "brief",
            "progress",
            "render",
            "export",
            "history",
            "list",
            "verify",
        ),
    ),
    (
        "When something is wrong",
        ("doctor", "upgrade", "recover", "loops", "rebuild", "replay", "cadence", "bisect"),
    ),
    (
        "Reading the queue",
        ("waves", "digest"),
    ),
    ("Help", ("help",)),
)


def help_dir() -> Path:
    return builtin_dir() / "help"


def _page(name: str, repo: Path | None) -> Template:
    """One help page by file name, project override first.

    Same precedence as `resolve_command`: `.ddflow/prompts/help/<name>.md` beats the
    shipped default, so a project can rewrite its own onboarding without a code change.
    One function for the index and the topics, because they differ only in whether the
    name had to be a known topic -- and two copies of a file-resolution rule is how the
    override silently stops working for one of them.
    """
    try:
        got = _loader().resolve(name, repo)
    except OverlayError as exc:
        raise TemplateError(str(exc)) from exc
    return Template(name, got.text, got.source, got.path)


def _loader() -> OverlayLoader:
    """The overlay of the shipped help pages (D-unify, B-uni-overlay.4):
    ``.ddflow/prompts/help/<name>.md`` over the package default."""
    return OverlayLoader(
        "help page", shipped_dir=help_dir(), project_subdir="prompts/help", suffix=".md"
    )


def resolve_topic(name: str, repo: Path | None = None) -> Template:
    if name not in TOPICS:
        raise TemplateError(
            f"unknown help topic {name!r}. Known: {', '.join(sorted(TOPICS))}. "
            f"`ddflow help` on its own lists them with a line each."
        )
    return _page(name, repo)


def grouped_tools(tools: Iterable[str]) -> list[tuple[str, list[str]]]:
    """Every tool, in reading order, under the group it belongs to.

    Generated from the registry the CALLER passes in, so it cannot drift: a tool that
    exists appears here, and one that does not cannot.

    Taken as an argument rather than imported, because `services/` sits BELOW
    `surfaces/` and importing `surfaces.mcp` from here inverts that -- which
    `tests/test_layering.py` caught the first time this was written the easy way. The
    surface owns its registry; this renders whatever it is handed.
    """
    names = list(tools)
    declared = {
        t: g
        for t in names
        if isinstance(tools, Mapping)
        and isinstance(tools[t], Mapping)
        and (g := tools[t].get("help_group"))
    }
    tools = names
    out: list[tuple[str, list[str]]] = []
    claimed: set[str] = set()
    for title, prefixes in _GROUPS:
        members = []
        for tool in sorted(tools):
            if tool in claimed:
                continue
            tail = tool.removeprefix("ddflow_")
            if any(tail == p or tail.startswith(f"{p}_") for p in prefixes):
                members.append(tool)
                claimed.add(tool)
        if members:
            out.append((title, members))
    # A tool that names its own group (`Command.help_group`) joins that heading, new or existing,
    # when no legacy prefix claimed it.
    for tool in sorted(set(declared) - claimed):
        title = declared[tool]
        for heading, members in out:
            if heading == title:
                members.append(tool)
                break
        else:
            out.append((title, [tool]))
        claimed.add(tool)
    unmapped = sorted(set(tools) - claimed)
    if unmapped:
        out.append(("Unmapped — add a prefix to `_GROUPS`", unmapped))
    return out


def render_index(repo: Path | None = None, *, tools: Iterable[str] = ()) -> str:
    """The front page: what this is, the loop, the topics, the inventory."""
    # A Mapping stays one: `grouped_tools` reads each tool's `help_group` from its values.
    tools = tools if isinstance(tools, Mapping) else list(tools)
    topics = "\n".join(f"  {name:<10} {desc}" for name, desc in TOPICS.items())
    inventory = "\n".join(
        f"{title}\n" + "\n".join(f"  {t}" for t in members)
        for title, members in grouped_tools(tools)
    )
    return render(_page("index", repo), topics=topics, inventory=inventory, tool_count=len(tools))


def update_kinds() -> str:
    """What `ddflow update` accepts per kind, read from the catalogue (`core.record_fields`): the
    help text, the CLI and the MCP parameters cannot disagree about it."""
    rows = [f"  {kd.kind:<9} {kd.accepts()}" for kd in RF.KINDS.values()]
    rows += [
        f"  {n:<9} (declared as a data kind: its own declaration lists the fields)"
        for n in RF.DATA_KIND_NAMES
    ]
    return "\n".join(rows)


def render_topic(name: str, repo: Path | None = None) -> str:
    if name == "update":
        return render(resolve_topic(name, repo), update_kinds=update_kinds())
    return render(resolve_topic(name, repo))
