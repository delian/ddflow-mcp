"""The first concrete lane: opencode (or its fork kilo) behind the ``Lane`` contract (SW-lane-opencode).

Process route: ``<binary> run --format json`` headless in the item worktree, driven by
``lane_headless.ProcessHeadless`` (a thin subclass states what THIS lane can do). Everything the
lane reads is lane-PRIVATE, under its own home: the provider block (``endpoint``, SW-local-endpoint),
the ddflow MCP server entry with the lane's identity, its instruction file, and the pre-tool plugin
hook (``swarm.lanehooks``, SW-lane-hooks, which asks the operator's consent for the plugin first).
Keys go by env NAME only. Nothing is written to the project, and no model is called here.

Honest by construction (D-swarm-answers): ``select`` prefers opencode and falls back to kilo, and says
which binary and version it used and whether the version was READ; a stream shape or flag nobody read on
the real tool is ``unverified`` in ``FACTS``. ``steer`` is not advertised (a headless run takes its
prompt as argv) and ``resume`` only when asked; ``usage`` is advertised from the ``step_finish`` line's
``part.tokens.total`` and ``part.cost`` (read live, SW-live-smoke).
A live run against a real model is the operator's call: ``LIVE_PROBE`` is always ``unavailable``.
ACP (``opencode acp``) can register as a further transport behind the same contract.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...adapters import env as ENV
from ...adapters import templates as _tpl
from ...config import Config
from ...infra import fsio, paths
from ...infra import proc as P
from .. import harnessreg, mcpconfig, modelreg
from .. import lane_iolog_view as IV
from .. import tmproot as TR
from .. import tmpspill as TS
from ..engines import stream_map
from ..harnessv2 import version_at_least
from ..lane_driver import (
    LaunchSpec,
    Result,
    lane_options,
    register_transport,
    unavailable,
)
from ..lane_headless import ProcessHeadless
from ..swarm import conformance as cf
from ..swarm import lanehooks as LH
from . import ended as EN
from . import endpoint as E
from . import isolation as ISO
from . import mcp_timeout

TRANSPORT = "opencode-process"
#: The only argv text: the task itself travels as an attached private file.
MESSAGE = "Do the task described in the attached file."
#: Preference order; the first one on the search path wins (opencode is the reference, kilo its fork).
BINARIES = ("opencode", "kilo")
#: OpenCode removed --dir by this major version; --worktree creates a tree instead.
OPENCODE_WITHOUT_DIR_MAJOR = 2
#: How a cleanup report's text starts a part that says something of the lane was NOT ended.
NOT_ENDED = "not ended: "


class CleanupReport(str):
    """What a cleanup did, as the one line it always was, with the parts that say something of
    the lane was NOT ended kept apart (``not_ended``): a caller reads those, never the prose."""

    not_ended: tuple[str, ...] = ()

    def __new__(cls, parts: tuple[str, ...] = (), not_ended: tuple[str, ...] = ()) -> CleanupReport:
        self = super().__new__(cls, "; ".join(p for p in parts if p))
        self.not_ended = tuple(not_ended)
        return self


#: Machine-local override per binary: ``DDFLOW_<NAME>_BIN`` names the executable (never committed).
ENV_PATTERN = "DDFLOW_{}_BIN"
#: Directories searched after PATH (kilo installs under the user's local bin).
EXTRA_DIRS = ("~/.local/bin",)
LIVE_PROBE = unavailable(
    "live smoke run against a model: calls an endpoint and uses a key, so it needs the operator's "
    "consent; run `ddflow lanes state` once approved and record the verdict"
)
#: Facts about the run command and its stream: (value, status, where it was read).
FACTS = {
    "run --format json --model": (
        "kilo 7.8.18 and opencode 2.3.0 run --help",
        "verified",
    ),
    "--auto (permissions)": ("kilo 7.8.18 and opencode 2.3.0 run --help", "verified"),
    "mcp+instructions+provider in home config": (
        "`debug config` on a scratch HOME",
        "verified: kilo 7.8.18, opencode 1.19.0",
    ),
    "plugin dirs (plugin, plugins) in home config": (
        "opencode 1.19.0 debug config",
        "verified; event names unverified",
    ),
    "acp subcommand": ("opencode 1.19.0 acp --help", "exists; not used (later transport)"),
    "json stream shape (step_start, tool_use, step_finish, error)": (
        "kilo 7.8.18 (SW-live-smoke) and 7.8.40 run --format json, read live; tests/test_kilo_run_stream.py",
        "verified",
    ),
    "usage tokens in stream": (
        "kilo 7.8.18 (SW-live-smoke) and 7.8.40 step_finish part.tokens.total (per step) and part.cost (0 on a local model)",
        "verified",
    ),
}
#: E5 rules for ``run --format json`` lines, read live on kilo 7.8.18 (SW-live-smoke).
STREAM_RULES = (
    {"when": {"path": "type", "equals": "step_start"}, "emit": "started",
     "fields": {"session": "sessionID"}},
    {"when": {"path": "type", "equals": "tool_use"}, "emit": "tool",
     "fields": {"name": "part.tool", "action": "part.state.input.action",
                "error": "part.state.error", "output": "part.state.output",
                "status": "part.state.status"},
     # 2.x Code Mode: the tools its `execute` ran (ddflow's among them) are only listed here
     "expand": {"path": cf.NESTED_CALLS, "whole": ["output"],
                "fields": {"name": "tool", "action": "input.action", "status": "status"}}},
    {"when": {"path": "type", "equals": "step_finish"}, "emit": "usage",
     "fields": {**EN.STEP_TOKEN_PATHS, "cost": "part.cost"}},
    # the model's prose (SW-live-smoke: `text` carries it). Every prose line settles: the newest is
    # the final message `spawn status --result` returns (AA-ext-final-text); a reader of a lane that
    # is still running gets its latest prose, with the result's `over` false until the lane ends
    {"when": {"path": "type", "equals": "text"}, "emit": "settled",
     "fields": {"text": "part.text"}},
    # Kilo (and 1.x) nest the message under `data`; opencode 2.x has it on `error` itself. A rule
    # tests one path, so these come after every other type: stray error data reclassifies none
    {"when": {"path": "error.data.message", "exists": True}, "emit": "error",
     "fields": {"message": "error.data.message"}},
    {"when": {"path": "type", "equals": "error"}, "emit": "error",
     "fields": {"message": "error.message"}},
)  # fmt: skip


@dataclass(frozen=True)
class Binary:
    name: str  #: harness id too (opencode | kilo)
    path: str
    version: str  #: "" when it could not be read
    read: bool  #: the version was READ from the binary now, not assumed

    def describe(self) -> str:
        v = self.version if self.read else "unknown (unread)"
        return f"{self.name} {v} at {self.path}"


def _version(path: str) -> str:
    got = P.capture([path, "--version"], timeout=30)
    out = got.stdout.strip().splitlines() if got.ran and got.returncode == 0 else []
    return out[-1].strip() if out else ""


def select(
    binaries: tuple[str, ...] = BINARIES,
    *,
    extra_dirs: tuple[str, ...] = EXTRA_DIRS,
    which: Callable[..., str | None] = shutil.which,
    version: Callable[[str], str] = _version,
    environ: Mapping[str, str] | None = None,
) -> Binary | Result:
    """The first of ``binaries`` that is installed, with its version: the ``DDFLOW_<NAME>_BIN``
    variable (an executable path), then PATH, then ``extra_dirs``."""
    environ = os.environ if environ is None else environ
    dirs = os.pathsep.join(str(Path(d).expanduser()) for d in extra_dirs)
    for name in binaries:
        override = environ.get(ENV_PATTERN.format(name.upper()), "")
        if override.startswith("~/") and environ.get("HOME"):
            override = environ["HOME"] + override[1:]  # the HOME of the mapping given, not ours
        override = os.path.expanduser(override)
        found = (
            (which(override) if override else None)
            or which(name)
            or (which(name, path=dirs) if dirs else None)
        )  # '' would mean cwd
        if found:
            found = os.path.abspath(found)  # a relative PATH entry must survive the cwd change
            v = version(found)
            return Binary(name, found, v, bool(v))
    return unavailable(f"none of {list(binaries)} is installed (PATH, {list(extra_dirs)})")


def instructions(
    agent: str,
    item: str,
    worktree: Path,
    *,
    ask_wait_s: int = 90,
    ran_anyway: Mapping[str, str] | None = None,
) -> str:
    return _tpl.DEFAULT.render_from(
        paths.package_dir() / "templates",
        "harness/opencode/instructions.md.j2",
        agent=agent,
        item=item,
        worktree=str(worktree),
        ask_wait_s=ask_wait_s,
        ran_anyway={e: b for e, b in (ran_anyway or {}).items() if e},
    )


def write_instructions(home: Path, text: str) -> Path:
    """Write the lane's private instruction file under ``home`` and return its path.

    The one writer of that file: the opencode lane and the generic lane's prepare both call it,
    so the managed-file name lives at this single site (r-reuse-core)."""
    instr = Path(home) / "ddflow-lane" / "AGENTS.md"
    instr.parent.mkdir(parents=True, exist_ok=True)
    fsio.atomic_write(instr, text, mode=0o600)
    return instr


def mcp_entry(
    repo: Path,
    agent: str,
    command: list[str] | None = None,
    *,
    worktree: Path | None = None,
    harness: str = BINARIES[0],  # the reference binary: the descriptor id is read, not retyped
    mcp: Any = None,
) -> dict[str, Any]:
    """The lane's ddflow MCP server in the opencode shape, with the lane's own identity.

    ``--repo`` names where the server is spawned -- the lane's WORKTREE, not the primary.
    Pinning it to the primary hid the launched tree from the MCP path, so `claim` answered
    `here=false` and created a SECOND worktree instead of adopting the one the lane was
    launched in (bug B7d091d0f35): ``repo_root`` resolves the worktree to the primary for
    the shared event log and keeps the worktree as ``called_from``, which is what makes
    `claim` adopt it. ``worktree`` defaults to ``repo`` only for callers that name the two
    alike (a test, or a lane launched in the primary itself)."""
    tree = worktree if worktree is not None else repo
    argv = command or [
        sys.executable,
        "-P",  # or `-m` runs the ddflow of the lane's own worktree (B466060d8a2)
        "-m",
        "ddflow",
        "--repo",
        str(tree),
        f"--agent={agent}",
        "mcp",
    ]
    entry = mcpconfig.server_entry_for(
        mcpconfig.SHAPE_OPENCODE,
        {"command": argv[0], "args": argv[1:], "env": {"DDFLOW_AGENT": agent}},
    )
    # the descriptor's generous MCP tool timeout (B-lane-mcp-timeout-under-load); none if unverified.
    # ``mcp`` is the PROJECT-effective ``[mcp]`` (a `.ddflow/harnesses.d` override), else the shipped one
    if mcp is None and (desc := harnessreg.get(harness)) is not None:
        mcp = desc.mcp
    return mcp_timeout.with_timeout(mcp, entry) if mcp is not None else entry


def _merge_config(path: Path, mcp: dict[str, Any], instr: Path) -> None:
    doc = json.loads(path.read_text("utf-8"))
    doc.setdefault("mcp", {})["ddflow"] = mcp
    doc["instructions"] = [*doc.get("instructions", []), str(instr)]
    fd = os.open(path, os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(json.dumps(doc, indent=2) + "\n")


def _effective_mcp(harness: str, descriptor: Any = None) -> Any:
    """The ``[mcp]`` this lane obeys: the project-effective descriptor's, else the shipped one."""
    desc = descriptor if descriptor is not None else harnessreg.get(harness)
    return getattr(desc, "mcp", None)


def argv_for(b: Binary, *, descriptor: Any = None) -> tuple[str, ...]:
    """The headless command; every value a whole-element placeholder (E4). The run command, the
    model and output flags and the ``--auto`` profile are read from the ``[headless]`` and
    ``[autonomy]`` sections of the binary's descriptor (kilo.toml, opencode.toml; XA-headless-
    facts-claude-kilo); ``descriptor`` replaces it (a test, a project override). The optional
    worktree flag and required task-file flag are ``[headless] dir_flag`` and ``file_flag``
    (XA-headless-dir-file-fields). OpenCode V2 omits ``dir_flag`` because its process already
    launches in the item worktree. Kilo and OpenCode V1 descriptors retain the optional flag;
    a legacy descriptor remaining after a V2 upgrade cannot reintroduce the rejected argument."""
    h = descriptor if descriptor is not None else harnessreg.get(b.name)
    head = h.headless if h is not None else None
    if head is None or head.none or not head.argv:
        raise ValueError(f"{b.name}: the descriptor gives no [headless].argv")
    if not head.file_flag:  # the task text reaches this lane only as a file
        raise ValueError(
            f"{b.name}: the descriptor gives no [headless].file_flag for the task file"
        )
    auto: tuple[str, ...] = ()
    if head.autonomy:
        profiles = h.autonomy.profiles if h.autonomy is not None and not h.autonomy.none else {}
        if head.autonomy not in profiles:  # a lane that cannot run unattended must not start
            raise ValueError(
                f"{b.name}: [headless].autonomy {head.autonomy!r} is not an [autonomy] profile"
            )
        auto = tuple(profiles[head.autonomy].split())
    version = b.version.lower().removeprefix(BINARIES[0]).strip().lstrip("v")
    major = version.partition(".")[0]
    opencode_v2 = (
        b.name == BINARIES[0]
        and b.read
        and major.isdigit()
        and int(major) >= OPENCODE_WITHOUT_DIR_MAJOR
    )
    # --dir is not a V2 cwd alias: an old override must not crash a softly upgraded binary.
    where = (head.dir_flag, "{dir}") if head.dir_flag and not opencode_v2 else ()
    # the task text is a private file (the closed placeholder list has no prompt); the file flag
    # takes a list, so it comes last and the one-line message first (run --help of both)
    # a private server that ends with the run, for a version that has the flag (B2da8e409cc)
    private = head.standalone_args(b.version, b.read)
    return (b.path, *head.argv[1:], *private, MESSAGE, head.output_flag, head.output_format,
            head.model_flag, "{model}", *where, *auto,
            head.file_flag, "{prompt_file}")  # fmt: skip


def _headless(name: str, descriptor: Any = None) -> Any:
    desc = descriptor if descriptor is not None else harnessreg.get(name)
    head = getattr(desc, "headless", None)
    return None if head is None or head.none else head


def service_note(b: Binary, *, descriptor: Any = None) -> str:
    """What the launch reports when the private-server flag could not be decided: the descriptor
    names one from a version on, and this binary's version was not read or holds no number.
    "" otherwise (a version known to be older simply has no such service)."""
    head = _headless(b.name, descriptor)
    if head is None or not head.standalone_flag or not head.standalone_since:
        return ""
    if b.read and version_at_least(b.version, head.standalone_since) is not None:
        return ""
    return (
        f"{b.name}: its version could not be read, so {head.standalone_flag} (from "
        f"{head.standalone_since}) was not passed: the run may use or start a background "
        "service that outlives the lane"
    )


def _not_the_lanes(home: Path, reg: Path, key: str, timeout_s: float) -> tuple[bool, str]:
    """(nothing to end, why the end command must not run): the registration names, under
    ``key``, the process the agent's stop will signal. It must be a live process that lives in
    the lane home (its HOME or cwd): a stale file can name a process that took the number since.
    ("", "") lets the command run."""
    try:
        pid = json.loads(reg.read_text(encoding="utf-8"))[key]
    except (OSError, ValueError, KeyError, TypeError):
        return False, f"{reg} names no process under {key!r}"
    if type(pid) is not int or pid <= 0:
        return False, f"{reg} names no process under {key!r}"
    if not P.alive(pid):
        return True, f"the process {reg.name} names ({pid}) is gone: nothing to end"
    root = str(home.resolve())
    inside = [w for w in P.home_and_cwd(pid, timeout_s) if w == root or w.startswith(root + os.sep)]
    if not inside:
        return False, f"process {pid} named by {reg} does not live in the lane home"
    return False, ""


def end_lane(
    home: Path,
    names: tuple[str, ...] = BINARIES,
    *,
    find: Callable[[tuple[str, ...]], Binary | Result] | None = None,
    run: Callable[..., Any] = P.capture,
) -> CleanupReport:
    """Run each family member's own end-of-lane command (``[headless] lane_end_argv``) under
    ``home``, where its ``lane_end_when`` shows there is something to end; empty when nothing
    was due. The agent's own stop is used, never a signal from here, and only for a registered
    process that is the lane's (``lane_end_pid_key``). Only ``HOME`` and ``PATH`` are handed
    over: a directory variable of the person's own session must not make their service the one
    that is stopped. What could not be ended is in the report's ``not_ended``, never dropped."""
    home, said, left = Path(home), [], []
    for name in names:
        head = _headless(name)
        if head is None or not head.lane_end_argv:
            continue
        reg = home / head.lane_end_when
        if head.lane_end_when and not reg.exists():
            continue  # this lane registered nothing: there is nothing of its own to end
        ended, text = _end_one(home, name, head, reg, find or select, run)
        text = text[:300] if ended else f"{NOT_ENDED}{text}"[:300]
        said.append(text)
        if not ended:
            left.append(text)
    return CleanupReport(tuple(said), tuple(left))


def _end_one(home: Path, name: str, head: Any, reg: Path, find: Any, run: Any) -> tuple[bool, str]:
    """(nothing of the lane is left by this member, what happened). The binary and its version
    are resolved FIRST (that can take a version probe), and whose process the registration
    names is read last, immediately before the command that will signal it: the agent's stop
    re-reads the pid itself, so the time between the two is kept to starting that command."""
    what = " ".join(head.lane_end_argv)
    b = find((name,))
    argv = () if isinstance(b, Result) else head.lane_end_for(b.version, b.read)
    if head.lane_end_pid_key:
        nothing, why = _not_the_lanes(home, reg, head.lane_end_pid_key, head.lane_end_timeout_s)
        if why:
            return nothing, why if nothing else f"`{what}` not run: {why}"
    if isinstance(b, Result):
        return False, f"`{what}` not run: {b.detail}"
    if not argv:
        return False, (
            f"`{what}` not run: {b.describe()} is not a version that has it "
            f"(from {head.lane_end_since})"
        )
    got = run(
        [b.path, *argv[1:]],
        timeout=head.lane_end_timeout_s,
        cwd=str(home),
        env={"HOME": str(home), "PATH": ENV.DEFAULT.get("PATH") or os.defpath},
    )
    if got.ran and got.returncode == 0:
        return True, f"`{what}` ended the lane's {name} service"
    if got.ran:
        tail = (got.stderr or got.stdout).strip().splitlines()[-1:]
        return False, f"`{what}` failed (exit {got.returncode}): {' '.join(tail)}"
    return False, f"`{what}` not run: {got.error}"


def lane_argv(b: Binary, *, descriptor: Any = None) -> tuple[str, ...] | Result:
    """``argv_for``, or an ``unavailable`` Result naming the descriptor key to add: a project
    override written before a field existed (``.ddflow/harnesses.d/<id>.toml`` replaces the whole
    shipped descriptor) is refused with its fix, before any lane file is written."""
    try:
        return argv_for(b, descriptor=descriptor)
    except ValueError as e:
        return unavailable(
            f"{e}: add it to .ddflow/harnesses.d/{b.name}.toml if that override exists "
            f"(the shipped {b.name}.toml has it; `ddflow harness show {b.name}`)"
        )


def _with_session(
    b: Binary, argv: tuple[str, ...], *, descriptor: Any = None
) -> tuple[str, ...] | Result:
    """``argv`` with ``[headless].resume_flag {session}`` before the message (the file flag takes
    a list, so it stays last); unavailable when the descriptor names no resume flag."""
    h = descriptor if descriptor is not None else harnessreg.get(b.name)
    flag = h.headless.resume_flag if h is not None and h.headless is not None else ""
    if not flag:
        return unavailable(f"{b.name}: the descriptor gives no [headless].resume_flag: no resume")
    at = argv.index(MESSAGE) if MESSAGE in argv else len(argv)
    return (*argv[:at], flag, "{session}", *argv[at:])


@dataclass(frozen=True)
class LanePrep:
    binary: Binary
    spec: LaunchSpec
    hooks: LH.Prepared
    endpoint: E.Prepared
    home: Path
    notes: tuple[str, ...] = ()  #: what the launch reports (an unrelocatable tool-output spill)

    @property
    def level(self) -> str:
        """Hook strength reported honestly: prevent (plugin) or detect (commit only)."""
        return self.hooks.level


def prepare(  # noqa: PLR0913 - one call that writes the whole private lane
    cat: modelreg.Catalog,
    route: str,
    *,
    repo: Path,
    worktree: Path,
    home: Path,
    agent: str,
    prompt: str,
    item: str = "",
    state: Any = None,
    model: str = "",
    binary: Binary | None = None,
    require_tools: bool = True,
    allow_unverified: bool = False,
    cfg: Config | None = None,
    mcp_command: list[str] | None = None,
    session: str = "",
    descriptor: Any = None,
) -> LanePrep | LH.Consent | Result:
    """Write the lane's private config and return the launch. ``Consent`` (the plugin needs the
    operator's approval) or an ``unavailable`` Result means no model was reached and the lane
    must not start; some files may remain under ``home``: ``cleanup`` removes them."""
    b = binary or select()
    if isinstance(b, Result):
        return b
    argv = lane_argv(b, descriptor=descriptor)
    if isinstance(argv, Result):
        return argv
    if session:  # resume: the descriptor's resume flag with the session, before the message
        argv = _with_session(b, argv, descriptor=descriptor)
        if isinstance(argv, Result):
            return argv
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    hooks = LH.prepare(repo, worktree, home, b.name, agent, state=state,
                       allow_unverified=allow_unverified)  # fmt: skip
    if not isinstance(hooks, LH.Prepared):
        return hooks
    conf = cfg or Config()
    try:
        tmp_env = TR.lane_env(repo, conf, agent)
    except TR.TmpError as e:
        return unavailable(str(e))
    ep = E.prepare(cat, route, b.name, home, model, require_tools=require_tools,
                   allow_unverified_harness=allow_unverified)  # fmt: skip
    if isinstance(ep, Result):
        return ep
    desc = descriptor if descriptor is not None else harnessreg.get(b.name)
    ran_anyway = desc.headless.ran_anyway_errors if desc and desc.headless else {}
    instr = write_instructions(
        home,
        instructions(
            agent, item, worktree, ask_wait_s=conf.agent.ask_wait_s, ran_anyway=ran_anyway
        ),
    )
    eff = _effective_mcp(b.name, descriptor)
    _merge_config(
        ep.config,
        mcp_entry(repo, agent, mcp_command, worktree=worktree, harness=b.name, mcp=eff),
        instr,
    )
    opts = lane_options(conf)
    try:
        env_in = ISO.inherited(conf, repo, opts.pop("pass_env"))
    except harnessreg.DescriptorError as e:  # which variables to hold back is then unknown
        return unavailable(f"a harness descriptor cannot be read ({e}): fix that file, then re-run")
    pass_env = tuple(dict.fromkeys((*env_in.names, "PATH")))  # the binary needs PATH
    spec = LaunchSpec(
        name=agent,
        argv=argv,
        values={
            "model": ep.model,
            "dir": str(worktree),
            **({"session": session} if session else {}),
        },
        prompt=prompt,
        cwd=str(worktree),
        env=dict(ep.env),
        secret_env=dict(ep.secret_env),
        fixed_env={**hooks.env, **tmp_env, **(mcp_timeout.launch_env(eff) if eff else {})},
        home=home,
        pass_env=pass_env,
        stream_rules=stream_map.parse_rules(list(STREAM_RULES)),
        io_log=IV.for_launch(repo, conf, agent),
        **opts,
    )
    return LanePrep(
        b,
        spec,
        hooks,
        ep,
        home,
        tuple(
            n
            for n in (
                env_in.note,
                TS.gap(conf, b.name, TR.is_system(repo, conf)),
                service_note(b, descriptor=descriptor),
            )
            if n
        ),
    )


def cleanup(home: Path) -> CleanupReport:
    """End what the agent left running under ``home`` (its own end-of-lane command), then remove
    the hook files and the git hook ``prepare`` installed (the home itself is the caller's)."""
    ended = end_lane(Path(home)) if Path(home).is_dir() else CleanupReport()
    return CleanupReport((str(ended), LH.remove(Path(home))), ended.not_ended)


class OpenCodeLane(ProcessHeadless):
    """``ProcessHeadless`` that states only what this lane can do: no ``steer`` (the prompt is
    argv), ``usage`` from the ``step_finish`` line, ``resume`` only if a spec asks."""

    capabilities = frozenset({"interrupt", "tool_events", "usage"})


def conformance(
    lp: LanePrep,
    params: cf.Params,
    *,
    revoke: Callable[[], None] | None = None,
    lane: str = "",
) -> cf.Report:
    """Grade the lane (SW-conformance levels 1 to 7) with its own hook probe. Pass a stub
    endpoint and a stub binary in tests; a real model is never reached unless the caller does."""
    return cf.run(
        lane or lp.spec.name,
        OpenCodeLane(),
        lp.spec,
        params,
        hook_probe=LH.hook_probe(lp.home),
        revoke=revoke,
    )


register_transport(TRANSPORT, OpenCodeLane)
