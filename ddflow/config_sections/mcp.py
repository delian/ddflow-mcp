"""The `[mcp]` section: its dataclass, the values it accepts and its knob docs.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ._docs import declare, int_at_least, knob

#: The tool tiers `[mcp].tools` accepts. Kept here, not imported from the MCP surface, so
#: config validation does not depend on the surface above it; `tests/test_mcp_tool_tiers.py`
#: asserts the two lists agree.
MCP_TOOL_TIERS = ("core", "standard", "all")

#: What `[mcp].tools` accepts: the profiles of `surfaces/tools/profiles.py` (`auto` is the lean
#: core unless the client table names another) and the flat tiers above.
MCP_TOOL_CHOICES = ("auto", "lean", "families", "hot+families", *MCP_TOOL_TIERS, "full")
#: The default of `[mcp].rare_tools`: the tools an agent's daily loop never reaches, measured
#: (MTD-move-rare-tools-out-of-default: one MCP call (metrics) of 5,826 in 1,335 Claude Code transcripts and, by
#: the CLI, a handful to a few hundred against thousands for the loop's own verbs). The first three
#: are 7 KB of the flat list on their own.
MCP_RARE_TOOLS = (
    "ddflow_hooks",
    "ddflow_metrics",
    "ddflow_perf",
    "ddflow_vigil",
    "ddflow_digest",
    "ddflow_dispatch",
    "ddflow_restart",
    "ddflow_kill",
    "ddflow_bug_duplicate",
    "ddflow_bug_stopped_failing",
    "ddflow_paths",
    "ddflow_archdeps",
    "ddflow_constellation",
    "ddflow_watch",
    "ddflow_render",
    "ddflow_correct",
    "ddflow_spawn",
    "ddflow_checkpoint",
    "ddflow_submodules",
    "ddflow_handoff",
    "ddflow_scan",
)
#: A tool name of `[mcp].rare_tools`, with or without the `ddflow_` prefix.
_TOOL_NAME = re.compile(r"[a-z][a-z0-9_]*")
#: `[mcp].next_hints`: how many next-step hints a state-changing result may carry.
MCP_NEXT_HINTS = ("off", "on", "1", "2", "3")
#: `[mcp].output_schemas`.
MCP_OUTPUT_SCHEMAS = ("off", "on")
#: `[mcp].tasks`.
MCP_TASKS = ("off", "auto")
#: `[mcp].on_upgrade`.
MCP_ON_UPGRADE = ("notify", "reexec", "off")
#: `[mcp].shim_hard_restart`.
MCP_HARD_RESTART = ("off", "on_upgrade", "auto")
#: A lane name of `[mcp].lane_tools` becomes part of a file name: no separators, and it starts
#: with a letter or digit, so never a dot or an option-like dash.
_LANE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def parse_lane_tiers(spec: str) -> dict[str, str]:
    """`[mcp].lane_tools` (`lane=tier,lane=tier`) as a dict; ValueError names the bad entry."""
    if not isinstance(spec, str):
        raise ValueError("must be a string of lane=tier pairs")
    out: dict[str, str] = {}
    seen: set[str] = set()
    for part in (p.strip() for p in spec.split(",")):
        if not part:
            continue
        lane, sep, tier = (x.strip() for x in part.partition("="))
        if not sep or not _LANE_NAME.fullmatch(lane) or ".." in lane:
            raise ValueError(f"{part!r}: expected lane=tier with a plain lane name")
        if tier not in MCP_TOOL_TIERS:
            raise ValueError(f"{part!r}: tier must be one of {', '.join(MCP_TOOL_TIERS)}")
        if lane.casefold() in seen:  # two names one file on a case-insensitive filesystem
            raise ValueError(f"lane {lane!r} is given twice (names compare without case)")
        seen.add(lane.casefold())
        out[lane] = tier
    return out


def _lane_tools_problem(v: object) -> str:
    """The `check` of `[mcp].lane_tools`: empty when it parses."""
    try:
        parse_lane_tiers(v)  # type: ignore[arg-type]
    except ValueError as e:
        return str(e)
    return ""


def _positive(v: object) -> str:
    """The `check` of a knob that is a finite number above 0."""
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v < float("inf")
    return "" if ok else "must be a finite number above 0"


def _rare_tools_problem(v: object) -> str:
    """The `check` of `[mcp].rare_tools`: empty when it is a list of tool names."""
    if not isinstance(v, list):
        return "must be a list of tool names"
    bad = [n for n in v if not isinstance(n, str) or not _TOOL_NAME.fullmatch(n.strip().lower())]
    return f"not a tool name: {bad[0]!r}" if bad else ""


@declare("mcp")
@dataclass
class McpConfig:
    """The MCP server's own knobs. A START-TIME choice: read once when a connection starts."""

    tools: str = knob(
        "auto",
        doc="Which tools `tools/list` advertises. `auto` (default) is `lean`, the 9 hot single tools plus the gate, bug, session, task, view and memory families (15 tools, about 30 KB), unless the client table names another profile for the connecting client. `families` is every family (24 tools), `hot+families` adds the 12 most-called direct tools (36). A family is ONE tool with an `action` (`ddflow_gate` with `action=record`); nothing is removed by a profile: every tool, every family action and every old tool name stays callable, and `ddflow_help` names what a profile hides. The flat tiers: `core` (the ~30 tools of the daily loop: brief, next, claim, gates, complete, merge, recall, bugs, lessons, decisions, sessions, setup, help), `standard` (core plus the commonly used rest) `all` (every tool except the rarely used ones, `[mcp].rare_tools`) or `full` (every tool, the rarely used ones included). A tool outside the tier is NOT removed: it stays callable by name, and `ddflow_help` and the connection instructions name what the tier hides. Read once at server start, so change it and restart the server; `listChanged` stays false. Set it to cut the ~90 KB tool list a client without deferred tool search pays in context every session (core is under 40 KB). A newer release's tier in a config file is tolerated (see below).",
        choices=MCP_TOOL_CHOICES,
        strictest=("full", "no safety dimension; every tool advertised, as without the knob"),
    )

    rare_tools: list[str] = knob(
        factory=lambda: list(MCP_RARE_TOOLS),
        doc="The rarely used tools: out of the flat `all` tier of `tools/list` (`full` lists them) and their OPTIONAL arguments out of their family's union schema, so the always-on list stays inside its byte budget. Tool names, with or without the `ddflow_` prefix; a name this version does not know (a newer release's) is ignored. Nothing is removed: each stays callable by its own name and by its family `action` (`ddflow_view action=perf`), takes the same arguments, and `ddflow_help` names what a tier hides. The default is the measured tail (hooks, metrics, perf, vigil, digest, dispatch, restart, kill, bug_duplicate, bug_stopped_failing, paths, archdeps, constellation, watch, render, correct, spawn, checkpoint, submodules, handoff, scan: one MCP call of 5,826 in 1,335 transcripts); `[]` makes none rare, and a tool you use daily belongs out of the list. Read once at server start, like `tools`.",
        check=_rare_tools_problem,
    )

    worker_tools: str = knob(
        "core",
        doc="The tool tier of the MCP config `ddflow adopt` writes for lane workers (`.ddflow/local/worker-mcp.json`, started with `claude --mcp-config <file> --strict-mcp-config`): it sets `DDFLOW_MCP_TOOLS` in the server's environment. `core` (default) saves ~27K first-turn tokens on a host that sends every schema (84.2K against 54.7K measured); `standard` or `all` for workers that need the rest. It hides schemas, never tools: every tool stays callable by name.",
        choices=MCP_TOOL_TIERS,
        strictest=(
            "core",
            "no safety dimension; fewer schemas advertised, every tool still callable",
        ),
    )

    lane_tools: str = knob(
        "",
        doc="Per-lane tool tier for the worker MCP config: comma-separated `lane=tier` pairs (tier `core`, `standard` or `all`), e.g. `impl=standard,review=all`. `ddflow adopt` writes `.ddflow/local/worker-mcp-<lane>.json` for each, the same server as `worker-mcp.json` with `DDFLOW_MCP_TOOLS` set to that lane's tier, so a lane that needs more than `[mcp].worker_tools` starts with `--mcp-config=` on its own file. Empty (default) writes none. A lane name starts with a letter or digit, then letters, digits, `.`, `_` or `-`; names compare without case. A file for a lane dropped from the list is named by adopt, not deleted. `ddflow doctor` counts a lane on `all` as it counts `[mcp].worker_tools`. It hides schemas, never tools.",
        check=_lane_tools_problem,
    )

    profile_lean_budget_tokens: int = knob(
        16000,
        doc="With `[mcp].tools = auto`, a session whose effective start budget (`[session].context_budget_tokens`, or its agent type's entry in `[session.context_budget]`, the smaller) is at most this many tokens gets the `lean` profile whatever the client table says. 0 turns it off. Keep it at or below `profile_mid_budget_tokens` (the first limit that fits wins). The profile is chosen once at `initialize` and a budget only ever narrows it. A client on the modern `server/discover` handshake sends no `clientInfo`, so it keeps the lean default, as it does for the client table.",
        check=int_at_least(0),
    )
    profile_mid_budget_tokens: int = knob(
        32000,
        doc="With `[mcp].tools = auto`, a session whose effective start budget is at most this many tokens (and above `profile_lean_budget_tokens`) gets no profile wider than `families`: a client table entry of `hot+families` is lowered to it. 0 turns it off.",
        check=int_at_least(0),
    )

    output_schemas: str = knob(
        "off",
        doc='Whether `tools/list` declares an `outputSchema` for every tool whose result is a JSON object of declared fields (not `show`, `decision_show` or `recall`, which answer one record or null, nor text), and a call returns that object also as `structuredContent` (not when it failed; MCP 2025-06-18 and later; an older client is served as with `off`). `off` (default): the result is the JSON text in the first content block only, and `tools/list` is as small as before. `on`: each object tool lists `{"type": "object", "properties": {"schema": {"const": "<tool>@<n>"}, <its declared fields>: {}}}` -- additive, nothing required -- and a bare-array tool lists its schema under `_meta["ddflow/outputSchema"]`, since an `outputSchema` must be an object. Costs about 16 KB more `tools/list` and every object result is sent twice (the text block and `structuredContent`). Every object result carries its `schema` tag either way. Read once at server start, so change it and restart the server.',
        choices=MCP_OUTPUT_SCHEMAS,
        strictest=("off", "no safety dimension; the smaller, unchanged tool list and result"),
    )

    state_cache: str = knob(
        "on",
        doc="Whether the MCP server keeps the folded state of the log between calls (D-perf-index 4). `on` (default): the calls that only read (`show`, `list`, `recall`, `gate status`, `bug search`) answer from it after taking in what any process appended since, so another call on an unchanged log reads and folds nothing; a log that changed in any other way is read whole again. It costs the memory of one state for the server's life. `off`: every call reads the log, as before. Nothing is stored on disk either way. Read once at server start.",
        choices=("on", "off"),
        strictest=("off", "no safety dimension; every call reads the log"),
    )

    next_hints: str = knob(
        "off",
        doc="Whether a state-changing MCP result carries an advisory `next` field: up to 3 hints (and 400 bytes) of `{tool, why, args_hint}` naming what usually follows, from the result already computed (a claim points at `gate status`; `gate status` at the first open gate by kind, and at `merge` only once every gate carries an outcome; `merge` at `complete`; `complete` at `next`; `bug found` at its fix task; `next` at claiming the first ready item). `off` (default: whether hints save wrong calls was not measured); `on` is 3; `1`, `2` or `3` cap the count. A hint names a tool the connection's profile lists (a family action on a family profile, dropped when the profile does not list it); `why` is a fixed sentence, never record text. Advisory: the tool it names still checks the world. Read once at server start.",
        choices=MCP_NEXT_HINTS,
        strictest=("off", "no safety dimension; the unchanged result"),
    )

    tasks: str = knob(
        "off",
        doc='Whether a long operation (`ddflow_gate_run`, `ddflow_review`, `ddflow_job_run`) is answered with an MCP Task (extension `io.modelcontextprotocol/tasks`, stable at protocol revision 2026-07-28) instead of blocking: `resultType: "task"` with a `taskId`, `pollIntervalMs` and `ttlMs`, which the client polls with `tasks/get` and stops with `tasks/cancel`. `off` (default, r-safe-by-default: nothing changes until you choose): no task is ever returned and the server does not advertise the extension. `auto`: a task is returned ONLY to a client that declared the extension in the `_meta` of that very request on a 2026-07-28 connection; every other client, and every older revision, gets the plain result as before. The task id is the id of a detached ddflow job, so it survives a client reconnect and a server restart. Read per call.',
        choices=MCP_TASKS,
        strictest=("off", "no task is returned; the plain blocking result, as before"),
    )

    task_ttl_s: int = knob(
        3600,
        doc="How long, in seconds, a task id stays answerable by `tasks/get` (reported as `ttlMs`); past it the id is unknown. The job and its log stay in the event log and `ddflow job list`. Read per call.",
        check=int_at_least(1),
    )

    task_poll_ms: int = knob(
        2000,
        doc="The `pollIntervalMs` a task asks its client to wait between `tasks/get` calls, in milliseconds. Read per call.",
        check=int_at_least(100),
    )

    task_max: int = knob(
        4,
        doc="At most this many tasks still running per project at once; the next long call is answered with a plain error naming the cap rather than a task (r-bounded-everything). Read per call.",
        check=int_at_least(1),
    )

    on_upgrade: str = knob(
        "notify",
        doc="What a running MCP server does once ddflow was upgraded under it (the installed package, or this project's log, is newer than the code the server imported). `notify` (default): a write the old code would refuse on version skew is answered with the one fix instead (reconnect the MCP server), flagged `restart_required` in the result meta, and every other call carries a one-line note; reads keep working. `reexec`: after answering the current call, once no other request is in flight or waiting, the server replaces itself with the installed code on the same stdio (same protocol, client and declared identity), so the next call just works; with no newer installed package (a restart would change nothing) it behaves as `notify`. `off`: no check, the skew refusal is shown as it is. Checked on a call at most once per `stale_check_every_s`, and on every skew refusal. Unlike `tools`, read per call, so a change applies to a running server.",
        choices=MCP_ON_UPGRADE,
        strictest=("notify", "no restart of the process; the agent is told what to do"),
    )

    stale_check_every_s: float = knob(
        60.0,
        doc="Seconds between a running MCP server's looks at the installed package and the project log's version stamps (`on_upgrade`), on the calls that succeed: each look reads the installed version from disk and folds the log, so it is bounded, not per call. A skew refusal always looks at once. 0 looks on every call.",
    )

    busy_after_s: float = knob(
        10.0,
        doc="The most seconds one MCP call to an everyday verb (claim, heartbeat, release, gate record and skip, task add, update, bug found, and the decision, lesson, memory, research and session records) waits for the event log's lock, all its waits together, while another process holds it. Past it the call answers `busy: retry in S s, lock held by pid N (command)` with `busy`, `retry_in_s` and `holder` in the result's `_meta` (exit 2) instead of outliving the client's timeout (-32001). A busy answer means nothing was written, so the same call is safe to repeat. The bound is on waiting for the lock, not on reading the log; a lock one process keeps is answered before the log is read. Once a call has written, the rest of it waits as long as `[lease].acquire_timeout_s` allows. It only shortens a wait; long runs (gate run, review, merge, complete) and the CLI are not affected, and reads take no lock. Keep it below your client's tool timeout. 0 turns it off. Read per call.",
        check=lambda v: (
            ""
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < float("inf")
            else "must be a number, 0 or more, and finite"
        ),
    )

    progress_s: float = knob(
        20.0,
        doc="Seconds between periodic `notifications/progress` for every `tools/call` whose request carries `_meta.progressToken`, including time queued behind another call. The notification echoes that token and increases `progress`; 0 sends no periodic frames beyond a tool's own per-line progress. Delivery is best effort and never changes the call's result. Some clients reset an idle timer on progress; independent wall-clock limits and clients that do not reset are unaffected. Read per call.",
        check=lambda v: (
            ""
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < float("inf")
            else "must be a number, 0 or more, and finite"
        ),
    )

    progress_queue_max: int = knob(
        1,
        doc="Most optional `notifications/progress` frames a call retains while its client is not accepting them. More frames may be coalesced or dropped under backpressure; cancellation may discard pending progress, but never changes the tool result. The default of 1 preserves one pending frame, chosen independently of `read_ahead_max`. At least 1: zero is never an unbounded queue. Read once when the call's sender is created.",
        check=int_at_least(1),
    )

    progress_max_message_chars: int = knob(
        500,
        doc="Most Unicode characters retained from a progress message after stripping whitespace. The default of 500 preserves existing progress text. Longer text is truncated, while the tool's result is not shortened by this progress setting. At least 1, never meaning unlimited. Read once when the call's sender is created.",
        check=int_at_least(1),
    )

    read_ahead_max: int = knob(
        64,
        doc="The most raw MCP requests the input reader may hold while a serial call runs. Reading ahead only marks tokened calls queued for progress; it never executes them concurrently. A full queue stops reads and leaves transport backpressure in place, bounding memory and heartbeat threads. Read once per connection.",
        check=int_at_least(1),
    )

    init_snapshot_max_age_s: float = knob(
        300.0,
        doc="`initialize` and `server/discover` answer from the cached interface snapshot (`.ddflow/local/mcp-interface.json`, written by a server after a handshake it rendered) when it is fresh: written by this ddflow version, for this connection's tool tier and interface digest, and at most this many seconds old. The instruction template is then not rendered, so the handshake costs milliseconds instead of seconds; the queue, companion and rules lines of the instruction text are those of the handshake that wrote the snapshot, so they may lag by up to this many seconds until the handshake text is made byte-stable (B-mcp-instructions-volatile-prefix), which is why the default is short; the volatile upgrade notice is said on the first tool result instead of in the handshake. A snapshot that is not fresh, or is unreadable, is ignored and the handshake is rendered live (and the snapshot rewritten). 0 turns it off: every handshake is rendered live. Read once per connection.",
        check=lambda v: (
            ""
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < float("inf")
            else "must be a number, 0 or more, and finite"
        ),
    )

    shim_restart_max: int = knob(
        3,
        doc="How many times the `ddflow-mcp` shim restarts its worker within `shim_restart_window_s` after it stopped (the first start is not counted). Past it, calls get a typed `worker_unavailable` error instead of another start, and the connection stays up; the budget refills as the window passes. 0 never restarts a stopped worker. The shim reads it from the interface snapshot the worker writes (ceiling 20).",
        check=int_at_least(0),
    )
    shim_restart_window_s: float = knob(
        60.0,
        doc="The window, in seconds, over which `shim_restart_max` counts worker starts (ceiling 3600). Read by the shim from the interface snapshot.",
        check=_positive,
    )
    shim_hello_timeout_s: float = knob(
        30.0,
        doc="Seconds the shim waits for a started worker's hello before it kills it and answers the call with a typed `worker_unavailable` error, and also the longest a write to a worker may stay blocked (a worker that stops reading its stdin that long is killed; the worker reads in its own thread, so a long tool never blocks it) (ceiling 300, floor 0.1). Read by the shim from the interface snapshot.",
        check=_positive,
    )
    shim_drain_timeout_s: float = knob(
        30.0,
        doc="Seconds the shim lets a worker finish its calls and drain when the client disconnects, before it kills the worker and answers what was in flight with a typed `worker_lost` error (ceiling 600). Read by the shim from the interface snapshot.",
        check=_positive,
    )
    shim_retiring_max: int = knob(
        3,
        doc="How many replaced workers may keep serving their running calls at the same time, per connection; each holds its own memory, up to a few GB on a large log. At the cap a busy worker is not replaced after a source change: it stays current, on the code it started with, until one of the others is gone (ceiling 16). Read by the shim from the interface snapshot.",
        check=int_at_least(1),
    )
    shim_retire_max_s: float = knob(
        21600.0,
        doc="The longest, in seconds, a replaced worker is left to the calls it still serves before the shim kills it and answers them with a typed `worker_lost` error, so a call that hangs cannot keep a worker forever. A replaced worker that serves nothing gets `shim_drain_timeout_s` to exit. The default is that of `[gates].max_run_timeout_s`, the longest a gate run may ask for (ceiling 86400, floor 1). Read by the shim from the interface snapshot.",
        check=_positive,
    )
    shim_stale_check_every_s: float = knob(
        2.0,
        doc="The least seconds between two looks of the shim at ddflow's python files on disk, made before it forwards a request: when they changed since its worker started, the worker is replaced first, so the call runs on the new code. A look costs one stat per file (a few milliseconds). 0 looks before every request; `on_upgrade = off` turns the look off (ceiling 3600). Not `stale_check_every_s`, which is the server's look at the installed version. Read by the shim from the interface snapshot, once per connection.",
        check=lambda v: (
            ""
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < float("inf")
            else "must be a number, 0 or more, and finite"
        ),
    )
    shim_hard_restart: str = knob(
        "off",
        doc="Whether the shim may replace ITSELF when its own code changed on disk (a worker swap never does that). `off` (default): it never does; the shim log and `ddflow doctor` say to restart the agent. `on_upgrade`: once `ddflow upgrade --apply` ran after the change, at one of the coming calls of the agent; code that came later waits for the next `ddflow upgrade --apply`. `auto`: whenever its code changed. The process and the client's connection stay, with the negotiated protocol, the client, the declared agent and the listen streams; the next call is slower by one worker start. It waits until no call runs, first tries the new shim in a separate process, and on any doubt keeps the old one serving and says why. Tries are bounded by `shim_restart_max` per `shim_restart_window_s`. Not possible on Windows, which cannot replace a process in place. Read by the shim from the interface snapshot, once per connection.",
        choices=MCP_HARD_RESTART,
        strictest=("off", "the process is never replaced; the agent is told to restart"),
    )
    shim_max_line_bytes: int = knob(
        16777216,
        doc="The longest line, in bytes, the shim accepts from the client or from a worker (ceiling 64 MiB, floor 1024). A client line over it is refused whole with a JSON-RPC error; a worker line over it stops that worker. Read by the shim from the interface snapshot.",
        check=int_at_least(1024),
    )
    announce_list_changed: bool = knob(
        True,
        doc="Announce a changed interface to the client after the shim swaps its worker for one with a different interface digest (SU-announce). The worker then declares `listChanged` true for tools and prompts; the shim sends `notifications/tools/list_changed` (and `prompts/list_changed`, best effort) on the legacy revisions, serves `subscriptions/listen` on 2026-07-28 and sends only the types the client asked for, and a client known to ignore it gets the restart notice instead (hard upgrade). Bursts are debounced (Cline 300 ms/2 s, opencode 100 ms). false: nothing is announced and `listChanged` stays false. Read by the shim from the interface snapshot, once per connection.",
    )
    tools_list_ttl_ms: int = knob(
        30000,
        doc="The `ttlMs` of a 2026-07-28 `tools/list` result from a worker behind the shim, in milliseconds, replacing the fixed one hour so a client's cached list converges after an upgrade; the result also carries the interface digest in `_meta['ddflow/interfaceDigest']`. 0 means do not cache. Has no effect when `announce_list_changed` is false (the fixed hour stays).",
        check=int_at_least(0),
    )
    observe_timeout_s: float = knob(
        10.0,
        doc="Seconds after an announced `list_changed` within which a `tools/list` from the same client counts as honouring it (one re-fetch = honours, recorded as observed); silence past it is one silent notification (ceiling 300, floor 0.05). Read by the shim from the interface snapshot.",
        check=_positive,
    )
    observe_silent_sessions: int = knob(
        2,
        doc="How many silent notifications in DIFFERENT sessions make a client count as ignoring `list_changed` (ceiling 20, floor 1); a later `tools/list` re-fetch overrides it. A verified or source row of the client table is never overwritten by silence. Read by the shim from the interface snapshot.",
        check=int_at_least(1),
    )
    observe_cache_rows: int = knob(
        64,
        doc="The most clients the observation cache `.ddflow/local/mcp-clients.json` remembers (ceiling 1024; the oldest rows are dropped past it). The cache holds, per client name and version, what was learned of its `list_changed` handling (honours, ignores, probe-silent) and the random ids of the sessions that were notified in silence, so that two silent sessions can be told apart across restarts. Names, versions and counters only; git-ignored. 0 keeps nothing on disk: the shim then only counts the sessions of its own process, so a client can never be learned to ignore. A file over 256 KiB, unreadable or of the wrong shape is ignored. Read by the shim from the interface snapshot.",
        check=int_at_least(0),
    )
    observe_cache_days: int = knob(
        90,
        doc="Days a client's row stays in the observation cache after it was last written (ceiling 3650, floor 1); a row older than this is dropped, so a client that changed is learned afresh. Read by the shim from the interface snapshot.",
        check=int_at_least(1),
    )
