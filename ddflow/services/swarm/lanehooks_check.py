"""The pre-tool check a lane's private hook runs: may THIS lane write THESE paths (SW-lane-hooks).

One matcher, ``core.globs`` (the one `check-commit` uses); this module reads the lane's own live
lease and nothing else. The hook runs it as ``__main__`` through `lanehooks.check_argv`'s
``python -E -P -c`` bootstrap (never ``-m``: that imports the lane worktree's ddflow), with
``--repo R --agent LANE`` and the harness's tool-call JSON on stdin; exit 2 refuses the call and
puts the reason on stderr (the exit-2 block mode of the command-hook dialects, and what the
plugin template turns into a throw). It reads `.ddflow/local/lease-snapshot.json`
(`enforce.hooksnap`), never the event log, for the lease and path decisions; only a refused shell
command appends one audit session note (best effort, the refusal stands if that fails), and only
a harness's own question tool (`[hooks] question_tools`) reads the log (the lane's item) and
appends the question it files (`services.question_route`; if that fails the plain refusal holds). It FAILS OPEN: a crash or an unreadable lease allows the
call with one fixed line, because a guard that fails closed on its own bug stops every lane.

A call that carries a file path is judged against the lease; a shell command is judged against
`[hooks].forbidden_commands` (`command_verdict`). A file write done THROUGH a shell command carries
no path, so it is caught by the lane's git pre-commit hook (detection, not prevention).
``PROBE_DIR`` is refused whatever the lease says: the hook-fires probe uses it to prove the
door works without needing a lease.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from collections.abc import Callable, Collection, Mapping
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.env import DEFAULT as ENV
from ...adapters.git import GitError
from ...config import Config
from ...core import leasesnap as hooksnap
from ...core.bookkeeping import SELF_MANAGED
from ...core.globs import inside
from ...infra import worktree as W
from ...infra.log import EventLog
from ...services import forbidden as FB
from ...services import forbidden_config as FC
from ...services import guard_runs as GR
from ...services import harnessreg
from ...services import question_route as QR
from ...services import roborev_routes as RR
from ...services.leases.lifecycle import acquire_files
from ...services.leases.model import LeaseError
from . import write_place as WP

#: Always refused: the conformance probe's path (never a real project path).
PROBE_DIR = "ddflow-hook-probe"
#: Keys a tool call's input may carry a file path under (Claude, opencode/kilo, Gemini).
PATH_KEYS = ("file_path", "filePath", "path", "notebook_path", "filepath")
#: Keys a tool call carries its arguments under (``toolArgs`` is Copilot's, ``toolInput`` is Grok's).
ARG_KEYS = ("tool_input", "toolArgs", "toolInput", "args")
#: The Copilot tools that write files. Its hook has no matcher, so reads arrive too: judging
#: one would refuse it, and under a lazy lease would lock the file it only read.
COPILOT_WRITE_TOOLS = ("create", "edit", "str_replace_editor", "apply_patch")
#: Tool names that only read are descriptor data (`[hooks] read_tools` of each harness): see
#: `known_read_tools`. A read names a path too, and judged like a write it would be refused now
#: that the deny reply is printed; hooks that send every call (no matcher) deliver reads.
#: Tool names whose `command` is a shell line judged against `[hooks].forbidden_commands`
#: (compared lower-cased): the built-in shell tools (the names `hooks run pre_tool` starts from)
#: and every `[hooks] shell_tools` a harness descriptor declares, and the project's `[hooks].shell_tools`, so a new agent's shell tool is data.
SHELL_TOOLS = ("bash", "run_shell_command", "shell")


def known_read_tools(extra: Collection[str] = ()) -> frozenset[str]:
    """The read-only tool names, lower-cased: every descriptor's `[hooks] read_tools` and ``extra``."""
    return frozenset(
        (
            *(t.lower() for t in extra),
            *(t.lower() for h in harnessreg.load() if h.hooks for t in h.hooks.read_tools),
        )
    )


def lane_denied_tools(harness: str = "") -> frozenset[str]:
    """The tool names a lane of ``harness`` may not call, lower-cased: that descriptor's
    `[hooks] lane_denied_tools` (data, never a name in this code). A lane whose harness is not
    known has none: a tool name means different things to different harnesses."""
    d = harnessreg.get(harness) if harness else None
    return frozenset(t.lower() for t in d.hooks.lane_denied_tools) if d and d.hooks else frozenset()


def denied_tool_verdict(
    payload: Any, harness: str = "", *, repo: Path | None = None, agent: str = ""
) -> tuple[int, str]:
    """(REFUSE, reason) when the call names a tool a lane of ``harness`` may not use, else (0, "").
    The harness's own question tool (`[hooks] question_tools`) is filed as a ddflow question first
    when the lane's ``repo`` and ``agent`` are known (HYB-route-agent-questions)."""
    if not isinstance(payload, dict):
        return 0, ""
    tool = str(payload.get("tool_name") or payload.get("toolName") or payload.get("tool") or "")
    if not tool or tool.lower() not in lane_denied_tools(harness):
        return 0, ""
    if repo is not None and agent and tool.lower() in QR.question_tools(harness):
        try:
            return REFUSE, QR.route(repo, agent, tool, tool_args(payload), Config.load(repo))
        except _FAIL_OPEN:  # filing failed: the plain refusal below still holds the tool back
            pass
    return REFUSE, (
        f"ddflow lane: the {tool} tool is not available to a lane: a headless run does not "
        "resume on it, so the item would be stranded. Stay in the run: wait with `ddflow wait` "
        "or short polls, and end your turn only after `ddflow complete`. A decision only the "
        'operator can make: ask it with `ddflow approvals question "..."` (MCP: `ddflow_session '
        "action=ask text=...`), then `ddflow wait --approval ID`."
    )


def shell_tools(extra: Collection[str] = ()) -> frozenset[str]:
    """The shell tool names, lower-cased: built-ins, descriptors', and ``extra`` (`[hooks].shell_tools`)."""
    return frozenset(
        (
            *SHELL_TOOLS,
            *(t.lower() for t in extra),
            *(t.lower() for h in harnessreg.load() if h.hooks for t in h.hooks.shell_tools),
        )
    )


#: The lines of an ``apply_patch`` patch text that name a file it writes.
PATCH_HEADER = re.compile(
    r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+?)[ \t\r]*$", re.MULTILINE
)
REFUSE = 2
NOTE_CRASH = "ddflow lane hook: the lease check could not run; the call is allowed (not checked)."


#: What unreadable or malformed lease data and hook input raise: a hook fails open on these.
_DATA_ERRORS = (OSError, LookupError, AttributeError, TypeError, ValueError)
#: What `main` fails open on: named classes (not `Exception`, which the BLE001 ratchet counts), so a
#: crash of any ordinary kind never blocks the agent and prints no traceback.
_FAIL_OPEN = (*_DATA_ERRORS, RuntimeError, ArithmeticError, ImportError)


def tool_args(payload: Any) -> dict[str, Any]:
    """A tool call's arguments, under the first of ``ARG_KEYS`` present. They may be an object
    or a JSON string (Copilot's docs show both); {} when neither reads as an object."""
    if not isinstance(payload, dict):
        return {}
    inp = next((payload[k] for k in ARG_KEYS if k in payload), None)
    if isinstance(inp, str):
        try:
            inp = json.loads(inp)
        except (ValueError, RecursionError):
            return {}
    return inp if isinstance(inp, dict) else {}


def write_tool_matcher(built_in: str, write_tools: Collection[str]) -> str:
    """Extend a harness matcher with the exact names configured by the project."""
    configured = [f"^{re.escape(name)}$" for name in write_tools if name]
    return "|".join((built_in, *configured))


def _patch_files(texts: Collection[Any]) -> list[str]:
    """The files the ``apply_patch`` patch texts among ``texts`` write."""
    return [n for t in texts if isinstance(t, str) for n in PATCH_HEADER.findall(t)]


def _copilot_paths(
    payload: dict[str, Any], inp: dict[str, Any], tool_name: str, write_tools: Collection[str]
) -> list[str] | None:
    """The paths of a Copilot call: [] for a tool that does not write, the patch's headers for
    ``apply_patch``; None to read the paths from the arguments like any other dialect."""
    is_writer = tool_name in (*COPILOT_WRITE_TOOLS, *write_tools)
    is_editor_view = tool_name == "str_replace_editor" and inp.get("command") == "view"
    if not is_writer or is_editor_view:
        return []
    if tool_name == "apply_patch":
        if named := _patch_files(inp.values() if inp else (payload["toolArgs"],)):
            return named
    return None


def paths_of(
    payload: Any,
    write_tools: Collection[str] = (),
    args: dict[str, Any] | None = None,
    tool: str = "",
    write_paths: Mapping[str, Collection[str]] | None = None,
    read_tools: Collection[str] = (),
) -> list[str]:
    """File paths a tool call may write, read from its arguments (`tool_args`); for Copilot's
    ``apply_patch`` also from the patch's headers, in a bare patch text or a field of one."""
    inp = tool_args(payload) if args is None else args
    tool_name = (
        str(payload.get("tool_name") or payload.get("toolName") or "")
        if isinstance(payload, dict)
        else ""
    ) or tool
    if tool_name.lower() in known_read_tools(read_tools):
        return []
    if isinstance(payload, dict) and "toolArgs" in payload:
        named = _copilot_paths(payload, inp, tool_name, write_tools)
        if named is not None:
            return named
    if tool_name == "apply_patch" and (named := _patch_files(inp.values())):
        return named  # codex: the patch text is in `command`, and names its files in headers
    by_tool = {name.lower(): found for name, found in (write_paths or {}).items()}
    keys = (*PATH_KEYS, *by_tool.get(tool_name.lower(), ()))
    return [str(inp[k]) for k in keys if isinstance(inp.get(k), str) and inp[k]]


def _relative(path: str, cwd: Path, root: Path | None = None) -> str | None:
    """``path`` (resolved against the call's ``cwd``, symlinks followed) relative to the lane
    worktree ``root`` -- where the lease globs are rooted -- or None when it leaves it."""
    root = cwd if root is None else root
    p = Path(path)
    real = os.path.realpath(p if p.is_absolute() else cwd / p)
    rel = Path(os.path.relpath(real, os.path.realpath(root)))
    if rel.parts[:1] == ("..",) or rel.is_absolute():
        return None
    return PurePosixPath(*rel.parts).as_posix()


class SnapshotUnusable(Exception):
    """The lease snapshot cannot be trusted: the call is allowed and the sentence says why."""


def _mine(repo: Path, agent: str) -> tuple[list[str], list[str]]:
    """(globs of the agent's live leases, shared globs) from the lease snapshot, which every
    lease event keeps current (LK-hook-snapshot): milliseconds, where folding the event log
    cost seconds. A missing, torn, newer or stale snapshot raises `SnapshotUnusable`."""
    snap = hooksnap.read(repo)
    if snap.status != hooksnap.OK:
        raise SnapshotUnusable(snap.note)
    globs: list[str] = []
    for lease in snap.live_for(agent, CLOCK.wall()):
        globs.extend(lease.get("globs", []))
    return globs, snap.shared


def _self_managed(rel: str) -> bool:
    """ddflow's own bookkeeping paths; a directory prefix matches only on its boundary."""
    if rel.startswith(WP.TREES + "/"):
        return False  # a worktree's files are its lane's work, not ddflow's bookkeeping
    return any(rel.startswith(m) if m.endswith("/") else rel == m for m in SELF_MANAGED)


def _holder(repo: Path, agent: str, rel: str) -> str:
    """The agent whose live lease covers ``rel`` (never ``agent`` itself), or "" when none is
    in the snapshot or it cannot be read. Cheap: it reads only the snapshot. Fails open: a
    holder it cannot name drops that clause, never the whole refusal.

    A LAZY lease covers exactly its ``held`` files (its ``globs`` are advisory intent); a
    declared lease covers its ``globs``. Reading the advisory globs of another agent's lazy
    lease here would over-refuse -- the whole point of lazy acquisition (DX-lease-lazy-acquire)."""
    try:
        snap = hooksnap.read(repo)
        if snap.status != hooksnap.OK:
            return ""
        now = CLOCK.wall()
        for lz in snap.leases.values():
            if lz.get("holder") == agent:
                continue
            if now - float(lz.get("renewed_at", 0)) > int(lz.get("ttl_s", 0)) + snap.grace_s:
                continue
            if lz.get("mode") == "lazy":
                if rel in lz.get("held", []):
                    return str(lz.get("holder", ""))
            elif any(inside(rel, g) for g in lz.get("globs", [])):
                return str(lz.get("holder", ""))
    except _DATA_ERRORS:  # a hint is never worth the refusal
        return ""
    return ""


def _lazy(repo: Path, agent: str) -> tuple[str, list[str], list[str], list[str]] | None:
    """(item id, held files, shared globs, new-file globs) of the agent's live LAZY lease,
    or None when it holds none (a declared lease, or none at all: the declared path judges it).
    A snapshot that cannot be trusted returns None, never raises: the declared path's own
    snapshot handling is the fail-open, and the declared (default) judgement must still run."""
    snap = hooksnap.read(repo)
    if snap.status != hooksnap.OK:
        return None
    now = CLOCK.wall()
    for item_id, lz in snap.leases.items():
        if lz.get("holder") != agent or lz.get("mode") != "lazy":
            continue
        if now - float(lz.get("renewed_at", 0)) > int(lz.get("ttl_s", 0)) + snap.grace_s:
            continue
        return item_id, list(lz.get("held", [])), snap.shared, snap.new_files
    return None


def _first_holder(repo: Path, agent: str, bad: list[str]) -> tuple[str, str]:
    """(the held path, its holder) of the first refused path another agent's live lease covers,
    or ("", "") -- enough for a refusal to say whom to wait for. A multi-file write may name
    files held by different agents; the first held one is enough."""
    for rel in bad:
        holder = _holder(repo, agent, rel)
        if holder:
            return rel, holder
    return "", ""


#: The options a refuse-write names, in the CLI and MCP form the harnesses accept.
OPTIONS = (
    "wait (`ddflow wait --lease <glob>` / MCP `ddflow_wait`), or open a task "
    "(`ddflow task add ...` / MCP `ddflow_task action=add`)"
)


def _acquire(
    repo: Path, agent: str, item_id: str, held: list[str], files: list[str]
) -> tuple[int, str]:
    """Acquire the exact ``files`` for the agent's LAZY lease at first write. A refusal of a
    KRONFLICT (a file another live lease already holds) is a REFUSE naming the holder --
    lock-at-first-write. A genuine crash fails open (NOTE_CRASH): the commit-time check is
    then the only authority."""
    new = [f for f in files if f not in held]
    if not new:
        return 0, ""
    try:
        cfg = Config.load(repo)
        acquire_files(EventLog(repo, log_cfg=cfg.log), cfg, item_id, agent, new)
    except LeaseError as why:
        return REFUSE, f"lane {agent}: {why}; {OPTIONS}"
    except _DATA_ERRORS:  # a hook fails open: a crash never blocks the agent
        return 0, NOTE_CRASH
    return 0, ""


def _lazy_verdict(
    repo: Path, agent: str, lazy: tuple[str, list[str], list[str], list[str]], rels: list
) -> tuple[int, str]:
    """Judge a write under a LAZY lease: allow own held files, exempt shared/new-file globs,
    acquire exact files that are free, refuse those another agent's lease holds (naming the
    holder). A refusal acquires nothing: a refused call writes no file."""
    item_id, held, shared, new_files = lazy
    refused: list[str] = []
    outside: list[str] = []
    take: list[str] = []
    for raw, rel in rels:
        if rel is None:
            outside.append(f"{raw} (outside the lane worktree)")
        elif _self_managed(rel) or any(inside(rel, g) for g in (*shared, *new_files)):
            continue
        elif rel in held:
            continue
        elif _holder(repo, agent, rel):
            refused.append(rel)
        else:
            take.append(rel)
    if outside:
        return REFUSE, f"lane {agent}: {', '.join(outside)} is outside the lane worktree"
    if refused:
        first, holder = _first_holder(repo, agent, refused)
        held_clause = f" and {holder} holds {first}" if holder else ""
        return REFUSE, (
            f"lane {agent}: {', '.join(refused)} is held by another lane{held_clause}; {OPTIONS}"
        )
    return _acquire(repo, agent, item_id, held, take)


def _identity_for_tree(
    repo: Path, agent: str, cwd: Path, *, derived_identity: bool = False
) -> tuple[str, Path | None, str]:
    """Return (identity, live lease root, cross-tree refusal) for one tool call.

    Explicit and ambient names stay authoritative, but a live worktree-bound lease may not write
    from another tree. Missing/default identities recover only one unambiguous live holder whose
    recorded tree contains the payload cwd. No-tree leases and unusable snapshots keep their old
    path through ``verdict``. It reuses the environment (ENV), clock (CLOCK) and worktree layout
    (W) ports with the validated lease snapshot; no new external dependency is introduced.
    """
    ambient = ENV.get("DDFLOW_AGENT", "")
    named = agent or ambient
    snap = hooksnap.read(repo)
    if snap.status != hooksnap.OK:
        return named, None, ""
    now, here = CLOCK.wall(), cwd.resolve()
    live = [
        lz
        for lz in snap.leases.values()
        if lz.get("worktree")
        and now - float(lz.get("renewed_at", 0)) <= int(lz.get("ttl_s", 0)) + snap.grace_s
    ]

    def contained(lz: dict) -> bool:
        root = W.load_path(repo, lz["worktree"]).resolve()
        return root == here or root in here.parents

    matches = [lz for lz in live if contained(lz)]
    if named and not derived_identity:
        own = [lz for lz in live if lz.get("holder") == named]
        own_matches = [lz for lz in matches if lz.get("holder") == named]
        if own and not own_matches:
            bound = W.load_path(repo, own[0]["worktree"]).resolve()
            return named, None, f"lane {named}: {here} is outside the lane worktree ({bound})"
        if own_matches:
            return named, W.load_path(repo, own_matches[0]["worktree"]).resolve(), ""
        return named, None, ""
    holders = {lz["holder"] for lz in matches}
    if len(holders) == 1:
        return holders.pop(), W.load_path(repo, matches[0]["worktree"]).resolve(), ""
    return named, None, ""


def _is_probe(raw: str, cwd: Path, root: Path | None) -> bool:
    rels = (_relative(raw, cwd, base) for base in (root, cwd))
    return any(r is not None and (r == PROBE_DIR or r.startswith(PROBE_DIR + "/")) for r in rels)


def _uncovered(repo: Path, lease: dict[str, Any], item: str, raw: str, rel: str) -> str:
    """Why ``lease`` does not cover ``rel`` of its own worktree, or ""."""
    holder = str(lease.get("holder", ""))
    snap = hooksnap.read(repo)
    if lease.get("mode") == "lazy":
        lazy = (item, list(lease.get("held", [])), snap.shared, snap.new_files)
        return _lazy_verdict(repo, holder, lazy, [(raw, rel)])[1]
    globs = lease.get("globs", [])
    if _self_managed(rel) or any(inside(rel, g) for g in (*globs, *snap.shared)):
        return ""
    return f"lane {holder}: {rel} is outside the item's lease globs ({', '.join(globs)}) of {item}"


def verdict(
    repo: Path,
    agent: str,
    paths: list[str],
    cwd: Path,
    root: Path | None = None,
    *,
    derived_identity: bool = False,
    project_only: bool = False,
) -> tuple[int, str]:
    """(0, "") to allow; (REFUSE, reason) to refuse. Raises only on what fail-open covers.
    ``project_only``: a file outside the project is not judged (operator, Qc3ea33ae02)."""
    if not paths:
        return 0, ""
    if probed := next((p for p in paths if _is_probe(p, cwd, root)), ""):
        return REFUSE, f"ddflow lane hook probe: {probed} is refused on purpose (the hook fired)"
    by_tree = _by_tree(repo, agent, paths, cwd, derived_identity)
    if by_tree.refused:
        return REFUSE, f"{by_tree.refused}; {OPTIONS}"
    rest = [p for p in by_tree.rest if not project_only or _relative(p, cwd, repo) is not None]
    if not rest:
        return 0, by_tree.note
    return _by_caller(repo, agent, rest, cwd, root, derived_identity)


def _by_tree(repo: Path, agent: str, paths: list[str], cwd: Path, derived: bool) -> WP.Judged:
    who = agent or ENV.get("DDFLOW_AGENT", "") or ""
    named, covered = bool(who) and not derived, partial(_uncovered, repo)
    return WP.judge(repo, who, paths, cwd, CLOCK.wall(), named=named, covered=covered)


def _by_caller(
    repo: Path,
    agent: str,
    paths: list[str],
    cwd: Path,
    root: Path | None,
    derived_identity: bool,
) -> tuple[int, str]:
    """The other paths, judged by the caller's own leases."""
    agent, leased_root, outside = _identity_for_tree(
        repo, agent, cwd, derived_identity=derived_identity
    )
    if outside:
        return REFUSE, outside
    root = leased_root or root
    rels = [(p, _relative(p, cwd, root)) for p in paths]
    try:
        lazy = _lazy(repo, agent)
        mine, shared = _mine(repo, agent) if lazy is None else (lazy[1], lazy[2])
    except SnapshotUnusable as why:
        return 0, f"{why} The call is allowed (not checked here)."
    if lazy is not None:
        return _lazy_verdict(repo, agent, lazy, rels)
    if not mine:
        return REFUSE, f"lane {agent} holds no live lease: stop; do not write any file"
    bad = []
    for raw, rel in rels:
        if rel is None:
            bad.append(f"{raw} (outside the lane worktree)")
        elif _self_managed(rel) or any(inside(rel, g) for g in (*mine, *shared)):
            continue
        else:
            bad.append(rel)
    if bad:
        held, holder = _first_holder(repo, agent, bad)
        held_clause = f" and {holder} holds {held}" if holder else ""
        return REFUSE, (
            f"lane {agent}: {', '.join(bad)} is outside the item's lease globs "
            f"({', '.join(mine)}){held_clause}; {OPTIONS}"
        )
    return 0, ""


#: One plain roborev command: the roborev word (also by path), then arguments; no assignment (`PATH=`
#: changes what runs), other command, wrapper, separator, substitution, redirect, variable, brace or glob.
_PLAIN_ROBOREV = re.compile(
    r"\s*"
    r"(?:[\w./~-]*/)?roborev(?:\s[^;&|()`$\\<>{}*?\[~\n]*)?\s*"
)
#: The options that name another repository or directory, matched whole.
_DIR_OPTIONS = frozenset({"--chdir", "--repo"})


def _route_verdict(command: str, cwd: Path) -> tuple[int, str]:
    """(REFUSE, reason) for a `roborev ... --agent/--model` command whose route no roborev
    configuration names: roborev would send the diff there, and the gate-record check only
    refuses the record afterwards (Bd4973218d6). Only ONE plain roborev command is judged in
    place: a line that runs anything else with it (a `cd`, a wrapper such as `env -C`, a
    chain, `sh -c`, a substitution), or names `--repo`, gives no way to tell which repository's
    configuration applies, so it fails closed instead of being parsed (every parse had another
    spelling). A line with no roborev word is not judged; a plain roborev command naming no
    route is allowed.

    Ports and adapters (service layer, no new port): the configuration comes through
    `roborev_routes` (its env/git/toml ports), the line through `forbidden.command_words`."""
    words = FB.command_words(command)
    found = [RR.overrides(shlex.join(w)) for w in words]
    routes = [(a, m) for runs, a, m in found if runs and (a or m)]
    # an allowlist, not a list of expansions to spot: any line with a roborev word is judged,
    # and only one plain roborev command is judged in place (the rest is refused below)
    if not any(runs for runs, _a, _m in found):
        return 0, ""
    plain = _PLAIN_ROBOREV.fullmatch(command) and len(words) == 1
    if not plain or any(w.partition("=")[0] in _DIR_OPTIONS for w in words[0]):
        return REFUSE, (
            "ddflow lane: refused before anything was sent: a roborev line that "
            "is not one plain roborev command (or that names --repo/--chdir), so the "
            "configuration that applies cannot be told. Run `roborev review ...` alone, from "
            "the lane worktree, in a call of its own."
        )
    if not routes:  # a plain roborev command naming no route: its own default agent
        return 0, ""
    agent, model = routes[0]
    try:
        why = RR.problem(cwd, agent, model, model_asked=bool(model))
    except GitError:  # could not tell is never a pass: nothing is sent until it is known
        why = "the repository holding the roborev configuration could not be found"
    if why:
        return REFUSE, (
            f"ddflow lane: refused before anything was sent: {why}. Run `roborev review` "
            "without --agent/--model, or review through `ddflow review <ID> --gate "
            "standards`; a route is added by the person naming it in .roborev.toml."
        )
    return 0, ""


def unjudged_shell_call(tool: str, args: Mapping[str, Any], cfg: Config) -> str:
    """Why this call of a shell tool runs a command `[hooks].forbidden_commands` cannot read,
    or "": a `restart` reruns a command the call does not carry (Kilo's background_process), and
    a `command` that is not a string is no line to judge. "" when nothing is forbidden."""
    command = args.get("command")
    if not cfg.hooks.forbidden_commands:
        return ""
    if str(args.get("action")).lower() == "restart":
        why = "restart runs a command this guard cannot see: stop it and start it with the command"
    elif command is not None and not isinstance(command, str):
        why = "its command is not a string, so it cannot be judged"
    else:
        return ""
    return f"ddflow: the {tool} call is refused; {why} ([hooks].forbidden_commands)."


def command_verdict(
    payload: Any, cfg: Config, cwd: Path, on_refusal: Callable[[Any], None] | None = None
) -> tuple[int, str]:
    """(REFUSE, reason) when the call is a shell command that breaks `[hooks].forbidden_commands`,
    else (0, ""): the same refusal `hooks run pre_tool` gives, for a harness whose hook is a plugin
    that can only throw on exit 2 (B-hook-deny-plugin-kilo-opencode)."""
    if not isinstance(payload, dict):
        return 0, ""
    tool = str(payload.get("tool_name") or payload.get("toolName") or payload.get("tool") or "")
    args = tool_args(payload)
    command = args.get("command")
    if tool.lower() not in shell_tools(cfg.hooks.shell_tools):
        return 0, ""
    if why := unjudged_shell_call(tool, args, cfg):
        return REFUSE, why
    if not isinstance(command, str):
        return 0, ""

    def listed() -> tuple[int, str] | None:
        refusal = FB.check(command, cfg, cwd=cwd)
        if refusal is None:
            return None
        with GR.Attempt() as noted:  # the audit note is best effort, whatever it raises
            if on_refusal is not None:
                on_refusal(refusal)
        lost = f" (not recorded: {type(noted.error).__name__})" if noted.error else ""
        return REFUSE, f"{refusal.message()}{lost}"

    return GR.first_refusal((listed, lambda: _refused(_route_verdict(command, cwd)))) or (0, "")


def _refused(answer: tuple[int, str]) -> tuple[int, str] | None:
    """A verdict as `guard_runs` reads one: None unless it refuses."""
    return answer if answer[0] else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lanehooks_check")
    ap.add_argument("--repo", required=True)
    ap.add_argument("--worktree", default="", help="the lane worktree (default: the call's cwd)")
    ap.add_argument("--agent", required=True)
    ap.add_argument("--harness", default="", help="the lane's harness (its lane_denied_tools)")
    a = ap.parse_args(argv)
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        cwd = Path(payload.get("cwd") or os.getcwd()) if isinstance(payload, dict) else Path.cwd()
        repo = Path(a.repo)
        cfg, unread = FB.load_config(repo)
        said = ""  # the lease check's note on a call it allowed

        def lease() -> tuple[int, str] | None:
            nonlocal said
            if unread is not None:  # only the command check has built-in settings to fall back on
                raise RuntimeError(str(unread)) from unread  # a class `_FAIL_OPEN` names
            paths = paths_of(payload, cfg.locks.write_tools)
            root = Path(a.worktree) if a.worktree else None
            code, said = verdict(repo, a.agent, paths, cwd, root)
            return _refused((code, said))

        def config() -> tuple[int, str] | None:
            paths = paths_of(payload, cfg.locks.write_tools)
            why = FC.tool_problem(repo, tool_args(payload), paths, cwd)
            return (REFUSE, why) if why else None

        def record(refusal: Any) -> None:
            log = EventLog(repo, a.agent, log_cfg=cfg.log)
            FB.record(log, cfg, refusal, "", "lane-plugin")

        def command() -> tuple[int, str] | None:
            code, why = command_verdict(payload, cfg, cwd, record)
            return _refused((code, why + (FB.built_in_note(unread) if code and unread else "")))

        with GR.noting() as missed:
            if not raw.strip() or not isinstance(payload, dict):
                GR.unchecked(
                    "the tool call, because its hook input is missing or not a JSON object"
                )
            found = GR.first_refusal(
                (
                    lambda: _refused(
                        denied_tool_verdict(payload, a.harness, repo=repo, agent=a.agent)
                    ),
                    config,
                    lease,
                    command,
                )
            )
        code, msg = found or (0, "\n".join(filter(None, (said, *missed))))
    except _FAIL_OPEN:  # fail open, no traceback
        print(NOTE_CRASH, file=sys.stderr)
        return 0
    if msg:
        print(msg, file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
