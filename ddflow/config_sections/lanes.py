"""The `[lanes]` section: the lane ledger and advisor (`ddflow lanes`).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, knob

#: `[lanes].job_unit`: how a detached job's cgroup is chosen (RS-lane-unit).
JOB_UNIT_MODES = ("auto", "off", "required")


def _whole(v: object) -> str:
    ok = isinstance(v, int) and not isinstance(v, bool) and v >= 0
    return "" if ok else "a whole number of zero or more"


def _exit_code(v: object) -> str:
    """A process exit code: a whole number 0..255 (a status byte; `range`, not a bound to tune)."""
    ok = isinstance(v, int) and not isinstance(v, bool) and v in range(256)
    return "" if ok else "must be a whole number from 0 to 255"


def _positive(v: object) -> str:
    ok = isinstance(v, int) and not isinstance(v, bool) and v >= 1
    return "" if ok else "a whole number of one or more"


@declare("lanes")
@dataclass
class LanesConfig:
    """The lane ledger: which agents work this project, in what state, and what to do next."""

    window_s: int = knob(
        86400,
        doc="How far back a lane's last event may be for `ddflow lanes` to list it (a lane holding a live lease is always listed). Older agents are history, not lanes.",
    )
    ghost_after_s: int = knob(
        7200,
        doc="Seconds without any event after which a lane that holds nothing is `gone`: left out of the default `ddflow lanes` table (counted in its footer, `--all` lists it), never offered work and never called `idle-with-ready-work`. A lane holding a lease is never gone. 0 keeps every lane in the window a lane.",
        check=_whole,
    )
    stale_after_s: int = knob(
        0,
        doc="Seconds without a heartbeat after which a lane that still holds its lease is reported `stale` instead of `working`. 0 (the default) uses lease.ttl_s, the moment the lease itself is due to lapse.",
    )
    fleet_window_s: int = knob(
        0,
        doc="How far back an agent's last event may be for `ddflow lanes fleet` to list it. 0 (the default) lists every agent the log has ever seen: the fleet registry is durable history, unlike the lane ledger's window_s.",
        check=_whole,
    )
    fleet_max_rows: int = knob(
        18,
        doc="Most agents `ddflow lanes fleet` lists: lost work first, then live work, then the most recently heard from. The cut says how many more there are. 0 lists every one.",
        check=_whole,
    )
    fleet_items: int = knob(
        5,
        doc="Items each agent's row in `ddflow lanes fleet` names, newest first; `items_total` still counts them all. 0 names none.",
        check=_whole,
    )
    fleet_failed_patterns: list[str] = knob(
        factory=lambda: [
            r"\b429\b",
            r"rate.?limit",
            r"spend.?limit",
            r"quota",
            r"overloaded",
            r"context (window|length|exhaust)",
            r"max.?tokens",
            r"crash",
            r"\bOOM\b",
        ],
        doc="Case-insensitive regular expressions: an agent that stopped with its item unfinished and whose recorded stop reason (session summary, lease expiry reason or release note) matches one is classed `failed` in `ddflow lanes fleet`; any other stop is `stalled`. A pattern that does not compile is skipped.",
    )
    fleet_reason_chars: int = knob(
        120,
        doc="Characters of a stop reason `ddflow lanes fleet` keeps and prints (made safe to print first). 0 prints none. The cut is for display only: failure patterns match the whole recorded reason.",
        check=_whole,
    )
    end_record: bool = knob(
        True,
        doc="Whether a lane supervisor writes one `lane.ended` event when a launched lane's run ends: its class (ok, launch_failed, auth, quota_limit, model_unavailable, crash, idle_timeout, lease_lost, budget_stopped, permission_stall, operator_stopped, no_result, refused, unchecked), exit meaning, limit and reset text, session id, token and cost totals (null when the lane reported none, never 0) and the event counters. `ddflow lanes` then shows the class instead of 'reason unknown' and `ddflow lanes advise` maps it to the move. When off, no end record is written and a stopped lane reads as before.",
        check=lambda v: "" if isinstance(v, bool) else "must be true or false",
    )
    end_append_attempts: int = knob(
        5,
        doc="Most tries of the one `lane.ended` append when the event-log lock is busy (each try already waits the lock's own bound); the pause between tries doubles from `end_append_backoff_s`. When every try times out the supervisor leaves the lane unsettled and `ddflow spawn stop <lane>` settles it from its kept stream. 1 means no retry.",
        check=_positive,
    )
    end_append_backoff_s: int = knob(
        1,
        doc="Seconds of the first pause between tries of the `lane.ended` append (see `end_append_attempts`); it doubles per try. 0 retries at once.",
        check=_whole,
    )
    transient_exit_code: int = knob(
        75,
        doc="An exit code that ends a lane as `transient` (`lane.ended` class `transient`) instead of a crash: 75, sysexits EX_TEMPFAIL, the convention Hermes uses for 'requeue me, this was not a failure'. A transient end releases the lane's lease so the item is ready again, and the claim does not count toward the `[loops].max_claims_per_item` thrashing threshold (a loop of them is still bounded by `[loops].max_transient_per_item`). A descriptor can name more codes with `transient` in its `[headless].exit_codes`. 0 turns the code off; an exit of 0 is never transient.",
        check=_exit_code,
    )
    run_idle_s: int = knob(
        900,
        doc="Seconds a spawned lane may be SILENT (no event on its stream) before its supervisor stops it and records `lane.ended` class `idle_timeout`. An agent can hide a rate-limit retry inside itself for minutes (some agents retry a rate limit for ten minutes a time), so its own stream cannot be trusted to end; the first run of a new agent home can also be quiet for a while. 0 turns the bound off. The stop is the interrupt first, then `stop_grace_s`.",
        check=_whole,
    )
    run_start_s: int = knob(
        120,
        doc="Seconds a spawned lane may take to show a FIRST sign of life: a stream event, a line of output, a hook call (the guard's mark or an entry in the lane's event log) or an open network connection leaving its processes (a client prints nothing while its model request is pending). With none of these it hung at startup: its evidence is kept, it is stopped, and `run_start_retries` says whether it is started again. Where the connections cannot be read (no procfs), or the harness has neither stream rules nor a blocking lane hook (nothing would show a tool it ran), this cannot be judged and only `run_idle_s` applies. 0 turns the limit off.",
        check=_whole,
    )
    run_start_retries: int = knob(
        2,
        doc="How many times a lane that hung at startup (`run_start_s`) is started again. Only such a hang is restarted, never a lane that showed any sign of life, so no model request or tool run is repeated. Each new start has its own `run_wall_s`. After the last try the lane ends failed, class `startup_hang`, and its item is released. 0 never restarts.",
        check=_whole,
    )
    run_wall_s: int = knob(
        0,
        doc="Seconds a spawned lane may run in total before its supervisor stops it and records `lane.ended` class `idle_timeout` (events do not extend it). 0, the default, sets no wall bound: the budget stop and `run_idle_s` bound a lane today; set it to cap a lane that keeps chattering without finishing.",
        check=_whole,
    )
    job_resume_wait_s: int = knob(
        3600,
        doc="Seconds a spawned lane's supervisor waits, after the lane ended its turn with its item unfinished, for the lane's OWN detached job (`ddflow job run`) to finish; the same session is then resumed once with the job's result (`ddflow spawn resume`, so `spawn.max_resumes` still bounds it). A job still running at the limit is left running (never killed) and the lane is marked `needs-resume` with the job id. 0 turns the wait off: the lane is only marked `needs-resume`.",
        check=_whole,
    )
    job_resume_poll_s: int = knob(
        10,
        doc="Seconds between the supervisor's looks at the lane's own detached job while it waits for it to end (`job_resume_wait_s`). A look reads the log and a process table entry, nothing more.",
        check=_positive,
    )
    job_resume_ends: list[str] = knob(
        factory=lambda: ["unfinished", "idle_timeout"],
        doc="The lane end classes after which the supervisor waits for the lane's own detached job and resumes the session when it ends (`job_resume_wait_s`): `unfinished` (it ended its turn with the item open) and `idle_timeout` (stopped for silence). An operator stop, a budget stop or a crash are not listed: add a class here to resume after it too, remove one to leave it to a manual `ddflow spawn resume`. Empty turns the job-end resume off.",
    )
    end_model_patterns: list[str] = knob(
        factory=lambda: [
            r"\b404\b",
            r"model.{0,40}(not found|unavailable|does not exist|no longer)",
            r"unknown model",
        ],
        doc="Case-insensitive regular expressions: a lane's `error` event whose message matches one ends the run as class `model_unavailable` (the model or route is gone, so retry another family) when the exit code and limit say nothing more specific. A pattern that does not compile is skipped.",
    )
    watch_interval_s: int = knob(
        5,
        doc="Seconds between redraws of `ddflow lanes --watch` when the log has not changed; a change in the log redraws at once. The watch only reads the log: it starts no daemon and spawns nothing.",
    )
    advise_max: int = knob(
        10,
        doc="How many moves `ddflow lanes advise` prints, most urgent first (stopped lanes with unfinished work, then glob stalls, then idle lanes beside ready work).",
    )
    idle_s: int = knob(
        1800,
        doc="Seconds a lane holding a lease may go without writing an event or heartbeating before `ddflow lanes --coordinator` flags it `idle`; the same silence turns a free lane's `idle-with-ready-work` into plain `idle`. 0 flags none (and puts no age limit on `idle-with-ready-work`).",
        check=_whole,
    )
    coordinator_max_rows: int = knob(
        15,
        doc="Most rows each section of `ddflow lanes --coordinator` (suites, holders, approvals, ready phases, chain) prints; the cut says how many more there are. 0 prints every row.",
        check=_whole,
    )
    brief_notes: int = knob(
        3,
        doc="How many of a lane's most recent session notes `ddflow lanes brief` quotes, fenced as data, under 'Previous run'. 0 quotes none.",
    )
    brief_text_chars: int = knob(
        1200,
        doc="Characters kept of each text a lane brief quotes (the objective, the last session summary, a note), cut at a line boundary.",
    )
    stop_grace_s: int = knob(
        10,
        doc="Seconds a lane driver waits after SIGTERM to a lane's process group before SIGKILL (`Lane.stop`, process-headless). 0 kills at once.",
    )
    guard_grace_s: int = knob(
        60,
        doc="Seconds after the first tool call that a spawned lane's guard (its blocking hook) must be asked about, within which the guard has to have run. After that the lane counts as not guarded: one with full access is stopped (class `unguarded`), any other goes on and `ddflow spawn status` says so. Raise it on a host where starting a process takes longer than this; it cannot be 0.",
        check=_positive,
    )
    event_buffer: int = knob(
        1000,
        doc="How many canonical events a lane driver keeps unread per lane; when a reader falls behind, the oldest are dropped and counted in the lane status (`dropped`), never silently.",
    )
    scope: str = knob(
        "none",
        doc="Extra containment for a launched lane beyond its process group: 'none' (the group alone) or 'systemd' (`systemd-run --user --scope`, so a cgroup holds everything the lane started). 'systemd' where it is not available makes the start report `unavailable`; it never falls back silently.",
        choices=("none", "systemd"),
        strictest=(
            "systemd",
            "the most containment; a start where systemd-run is missing then reports unavailable instead of running uncontained",
        ),
    )
    job_unit: str = knob(
        "auto",
        doc="Where a detached job (a spawned lane's supervisor, `job run`, `review --detach`, a task job) runs: auto | off | required. auto starts it in its own transient systemd user scope (`systemd-run --user --scope --unit ddflow-job-<owner>-<item>-<token>`, the same path ci suites take) when systemd-run and a user manager are usable, so a restart of the unit hosting the agents (claude-rc@<project>.service, KillMode=control-group) does not kill it, and otherwise starts the plain setsid launch instead, which stays inside the hosting cgroup; the job log's first line names the unit (or `none` and why). required refuses the launch rather than start the plain one. off is the setsid launch alone. A scope does NOT survive a reboot or a stop of the user manager (`systemctl stop user@UID`): docs/guide/workflow.md has the table. Stop a unit by hand with `systemctl --user stop <unit>.scope`; ddflow never stops one.",
        choices=JOB_UNIT_MODES,
        strictest=(
            "required",
            "no detached job runs uncontained: a host without a usable user manager refuses the launch",
        ),
    )
    job_park: bool = knob(
        True,
        doc="Whether a detached job's wrapper writes a park record to the job log when it is stopped by SIGTERM or SIGHUP (a `systemctl stop` of its unit, a user-manager shutdown): `ddflow-job-parked: <time> by SIGTERM; resume: <command>`, so `ddflow job list` says the job was parked and how to continue instead of 'killed'. False writes none. SIGKILL and a power cut write nothing either way.",
    )
    pass_env: list[str] = knob(
        factory=lambda: ["PATH", "LANG", "LC_ALL", "TERM", "TMPDIR"],
        doc="Environment variable NAMES a launched lane inherits from the launching process, besides its own private home and the key names its launch spec lists. Everything else is dropped, so the operator's credentials and settings do not reach the lane.",
    )
    gate_preflight: str = knob(
        "refuse",
        doc="What a launch does when a gate of the lane's item would be unavailable FOR THAT LANE. Before a lane starts, every gate of its item's pipeline is resolved in the lane's own environment (its private home, the variables `pass_env` lets through): the program a command gate runs, each configured reviewer (key readable, model independent of the lane's author, endpoint serving it) and each command-line companion that lists the gate (on the lane's PATH, its `lane_probe` passing). 'refuse' (the default) starts no lane while a gate has declared routes and none works, and names each gate, route and reason; 'warn' starts it and puts the same lines in the launch note; 'off' checks nothing. A gate ddflow could not judge (a probe that timed out, a keyed endpoint) is named as 'could not tell' and never refuses. A gate added to the configuration is checked like a shipped one.",
        choices=("refuse", "warn", "off"),
        strictest=(
            "refuse",
            "no lane starts with a gate it cannot run, so no work ends unreviewed",
        ),
    )
    share_home_vars: list[str] = knob(
        factory=list,
        doc="Variables that move an agent's config, data or session store (the XDG base directories, and each harness's own home variables such as the ones its descriptor names) that a lane MAY inherit when `pass_env` lists them. Empty (the default): none, so a lane never reads or writes the files of your own agent sessions; the launch says which ones it held back. Operator-only: a committed project file cannot set it.",
        operator_only=True,
    )
    http_url: str = knob(
        "",
        doc="Address of the agent server the `http-session` lane backend steers (a `serve` command that exposes sessions over HTTP), e.g. `http://127.0.0.1:<port>`. Empty (the default): the backend answers unavailable, never a guessed address. A non-loopback address is refused unless `http_allow_remote` is true. Not verified against a running server on this host.",
        operator_only=True,
    )
    http_user: str = knob(
        "",
        doc="User name of the server's basic authentication. Used only when the variable named by `http_password_env` holds a password.",
    )
    http_password_env: str = knob(
        "DDFLOW_LANE_HTTP_PASSWORD",
        doc="NAME of the environment variable holding the server's basic-auth password (never the password itself). Empty or unset: no Authorization header is sent. The password is never written to an outcome or the log. Operator-only: an agent cannot point it at another secret.",
        operator_only=True,
    )
    http_allow_remote: bool = knob(
        False,
        doc="Whether the `http-session` backend may talk to a server at a non-loopback address (localhost, 127.0.0.0/8, ::1), a private LAN address included. Off: such an address is refused (nothing leaves the machine without consent).",
        operator_only=True,
        check=lambda v: "" if isinstance(v, bool) else "must be true or false",
    )
    http_timeout_s: int = knob(
        10,
        doc="Seconds one request to the agent server may take, and how long the event stream is read for `logs` before it ends with no events.",
        check=_positive,
    )
    http_events_max_bytes: int = knob(
        65536,
        doc="Most bytes of the server's event stream `logs` reads in one call.",
        check=_positive,
    )
    http_max_children: int = knob(
        32,
        doc="Most child sessions of a lane's session `stop` and `unblock` will walk and abort (breadth first); the result says when the list was cut.",
        check=_positive,
    )
    http_routes: list[str] = knob(
        factory=list,
        doc="Overrides of the session routes the `http-session` backend calls, each `name=METHOD /path` with `{id}` for the session (names: prompt, abort, status, children, messages, events). Empty: the defaults.",
    )
    stream_rules_dir: str = knob(
        ".ddflow/streams.d",
        doc="Project directory (relative to the repository root) holding one `<harness>.toml` of `[[rule]]` stream rules per harness that a descriptor-driven lane launch starts (E5 rules: a `when` test, an `emit` event and `fields`). A harness with no file there launches with no stream events (no usage, no tool events, conformance level 1 cannot see `started`) and the launch says so; a harness that registers its own prepare carries its own rules and ignores it.",
    )
    auth: dict[str, list[str]] = knob(
        factory=dict,
        doc='Login files a lane may take READ-ONLY from the operator\'s home, per harness (AA-lane-native-auth): a table `[lanes.auth]` whose keys are harness ids and values lists of `~/` paths, e.g. `<harness> = ["~/.<agent dir>/<login file>"]` (`ddflow help lanes` has an example). A template with `auth = "harness_login"` copies them 0400 into the lane\'s private home (the real home is only read; the copies go with the lane) once a PERSON consented to exactly that list (`ddflow lanes approve auth:<harness>`; `revoke-auth:<harness>` withdraws it; `doctor` lists every pass-through). Empty (the default): no lane uses a harness login, only routes. Operator-only: a committed project file cannot set it, so a cloned project cannot make ddflow read a credential.',
        operator_only=True,
    )
    endpoint_slots: int = knob(
        1,
        doc="Lanes a local endpoint serves at once when its route declares no `concurrency` fact and `[schedule] resources` names no capacity for it (pool `ep-<route>`). The scheduler never plans more lanes than this on one endpoint, and a launched lane takes one flock slot of it.",
        check=lambda v: (
            ""
            if isinstance(v, int) and not isinstance(v, bool) and v >= 1
            else "a whole number of one or more"
        ),
    )
    external_consumers: dict[str, int] = knob(
        factory=dict,
        doc="Consumers of an endpoint that ddflow did not start, per route: a table `[lanes.external_consumers]` of `<route> = <count>` (a person's own agent session on the same endpoint, key or quota). They count against the route's slots like a lane, so a launch waits or is refused naming them instead of overrunning the endpoint. Empty: none declared (a user-run session is invisible to the slot files unless declared here). `docs/ddflow/coresident-agents.md` has the envelope.",
        check=lambda v: (
            ""
            if isinstance(v, dict)
            and all(
                isinstance(k, str) and isinstance(n, int) and not isinstance(n, bool) and n >= 0
                for k, n in v.items()
            )
            else "a table of route = whole number (0 or more)"
        ),
    )
    show_external: bool = knob(
        True,
        doc="List user-run agent sessions of known harnesses (found by a process scan of the same user, `[detect] process_names` of the descriptors) as read-only EXTERNAL rows in `ddflow lanes`, with the item of the live lease whose worktree holds their directory, so a control session does not start a duplicate on it. ddflow never controls, signals or reads the session's files. `docs/ddflow/coresident-agents.md`.",
    )
    external_runners: list[str] = knob(
        factory=lambda: ["node", "bun", "deno", "python*"],
        doc="Interpreter names (glob patterns) whose first script argument names the program for the EXTERNAL scan: an agent started as `node /path/<agent>` is recognised by `<agent>`. Add the launcher of an agent installed some other way.",
        check=lambda v: (
            ""
            if isinstance(v, list) and all(isinstance(x, str) and x for x in v)
            else "a list of names"
        ),
    )
    external_max_rows: int = knob(
        20,
        doc="Most external sessions `ddflow lanes` lists (the scan stops there).",
        check=_whole,
    )
    slot_wait_s: int = knob(
        600,
        doc="Seconds a launched lane waits for a free endpoint or GPU slot before giving up with a report (it holds no lease while it waits and starts no daemon). 0 tries each slot once.",
        check=_whole,
    )
    release_mode: str = knob(
        "flag",
        doc="Release at enqueue (`ddflow queue add ITEM --release`): the agent hands the item to the merge queue, gives up its lease and may claim the next item; the integrator runs the remaining machine gates and merges. 'off' refuses every release, 'flag' releases only when `--release` is given, 'auto' releases every item that is eligible when it is enqueued. An item is eligible only when each judgement gate of `release_gates` is recorded passed on the current tree (or skipped with its reason).",
        choices=("off", "flag", "auto"),
        strictest=(
            "off",
            "no item is released: the agent keeps its lease until the item is merged",
        ),
    )
    release_max: int = knob(
        4,
        doc="How many released items may wait for the integrator at once. The count and the new place are taken under one lock, so two releases never both take the last slot; a release over the cap is refused with the count (the agent keeps its lease and may enqueue without `--release`).",
        check=lambda v: (
            ""
            if isinstance(v, int) and not isinstance(v, bool) and v >= 1
            else "a whole number of one or more"
        ),
    )
    release_gates: list[str] = knob(
        factory=lambda: ["rubber_duck", "critic", "bug_hunt", "dedupe"],
        doc="The judgement gates that must already be recorded passed (on the tree as it is now) or skipped before an item may be released at enqueue. A gate not in the item's pipeline is not asked.",
    )
    release_machine_gates: list[str] = knob(
        factory=lambda: ["standards"],
        doc="Gates, besides ci and (by `[merge_queue].run_unit_tests`) unit_tests, that the integrator runs itself for a released item when they carry no passed outcome. Every other gate must carry an outcome before release.",
    )
    chain_ledger: bool = knob(
        True,
        doc="Record ordered lane assignments and their cursor as work completes; show them in `ddflow lanes --json`.",
    )
    chain_sticky: bool = knob(
        True,
        doc="Prefer a lane's recorded chain successor when it is ready. False uses the normal queue order.",
    )
    chain_max_items: int = knob(
        6,
        doc="Most items one lane chain holds (`ddflow next` / `ddflow dispatch` `chains`). Items that depend on each other, or write the same files, are placed one after another in the same lane; a longer run is cut here into consecutive chains, the later one carrying an `after` edge to the earlier. The operator's answer is 6 (D-autodrive-answers).",
        check=lambda v: (
            ""
            if isinstance(v, int) and not isinstance(v, bool) and v >= 1
            else "a whole number of one or more"
        ),
    )
    chain_max_est_tokens: int = knob(
        0,
        doc="Estimated tokens one lane chain may hold, the lane's budget; a chain is cut where the next item would pass it. 0 (the default) is unset: no token cut, because nothing estimates an item yet. With a budget set an item with no estimate counts as the whole budget and stands alone: unknown is not unlimited.",
        check=_whole,
    )
    chain_exclude_globs: list[str] = knob(
        factory=list,
        doc="Globs that never join two items into one lane chain, besides `[lease] shared_globs`: files nearly every item touches (a changelog, a hub module) that would otherwise chain the whole queue into one lane. Empty by default.",
    )
    foreign_ids_max: int = knob(
        16,
        doc="Most foreign ids (a control plane's agent id, a harness session id, a terminal handle, a tmux target) kept and shown per lane, the newest; a later record of the same backend and kind replaces the earlier. 0 keeps every one.",
        check=_whole,
    )
    chain_max_rows: int = knob(
        20,
        doc="Most chains `ddflow next --json` and `ddflow dispatch --json` return under `chains`, the earliest first (a chain's `after` edges only name earlier chains, so the cut list stays consistent); `chains_total` says how many there are. 0 returns every chain.",
        check=_whole,
    )
    park: bool = knob(
        True,
        doc="Park instead of drop (DX-park-record): a lane whose lease ends with a worktree behind it (a break for a waiter, an expiry, a forced release, `lanes park`) records `lane.parked` with the reason and what restores it, and keeps its work. false records nothing: the lease still keeps the worktree, but nothing says when to restore it.",
    )
    auto_resume: str = knob(
        "advise",
        doc="What happens when a parked lane's restore condition is met: 'advise' (default) lists it RESUME-READY, first in `ddflow lanes parked`, with its derived brief, for the master session to hand to a lane; 'off' only lists it. Launching a lane from the worktree belongs to the dispatcher (DX-dispatch-supervise), which adds 'act'.",
        choices=("off", "advise"),
        strictest=("off", "parked lanes are only listed, never advised for resume"),
    )
    park_report_s: int = knob(
        86400,
        doc="A parked lane still open after this many seconds is reported to the operator (`ddflow lanes parked` flags it OVERDUE) instead of silently waiting. 0 never reports.",
        check=_whole,
    )
