# MCP soft upgrades: decisions

Decision document for task `SU-decision` (phase `P-soft-upgrade`). Operator answers of 2026-10-21 (AskUserQuestion), recorded verbatim in the session log. Decision records: `D-soft-upgrade-architecture`, `D-soft-upgrade-rule`, `D-soft-upgrade-capability`.

Evidence: [mcp-client-matrix.md](research/mcp-client-matrix.md) (parts 1 and 2) and the `R-soft-*` research notes.

## 1. Architecture and transport (D-soft-upgrade-architecture)

- A stable stdlib-only stdio shim owns the client connection; a restartable worker does the work (options A+D). Hard upgrades use exec-restart of the shim.
- Shim-to-worker transport: stdio pipes to a child process (portable, including Windows).
- Rejected: in-process reload (stale module state, partial imports, no isolation on a failed load); a unix socket (not portable to Windows, adds a path and permission surface); option B or C alone (cannot cover a changed protocol or an old client).

## 2. The five-rung soft/hard rule (D-soft-upgrade-rule)

Precedence: rung 5's shim or protocol change is HARD and overrides every other rung, including a digest-unchanged or facade-on result. Otherwise an upgrade is SOFT when any of: the interface digest is unchanged; the client honours `list_changed`; facade mode (`ddflow_search` / `ddflow_call`) is on; the change is purely additive (rung 3: new tools appear after a restart for clients that ignore `list_changed`); or a changed schema of an existing tool is covered by one version of schema grace (rung 4).

1. digest unchanged: soft, nothing to announce.
2. client honours `list_changed`: soft, announce.
3. additive change: soft for every client; new tools appear after restart for clients that ignore `list_changed`.
4. changed schema of an existing tool: soft only if the worker accepts the previous arguments for one version (schema grace).
5. HARD: the shim or protocol itself changed (always, overriding rungs 1-4); or an incompatible change to an existing tool or prompt for a client that does not honour `list_changed`, with facade mode off and no schema grace.

Reconnect is a fallback tier only: no client lets a server request one, exit-and-respawn drops the in-flight call, and most clients keep the stale list. Rejected: treating every client that ignores `list_changed` as hard (the facade makes it soft).

## 3. Learning client capability (D-soft-upgrade-capability)

Client table by `clientInfo.name`, plus the 2026-07-28 `subscriptions/listen` opt-in, plus observation: one re-fetch within `[mcp].observe_timeout_s` (default 10) of a notification means honouring; `[mcp].observe_silent_sessions` (default 2) silent notifications in different sessions means ignoring. Both are knobs to be declared by `SU-observe-client-capability` (not yet in `[mcp]`; file, CLI, MCP, prompt; `D-company-workflows`, `r-everything-configurable`). No handshake probe (it would add a round trip and a false signal for clients that answer without acting).

## Consequences

- SU-worker-proto, SU-shim, SU-digest, SU-upgrade-integration, SU-observe-client-capability and SU-reconnect-fallback implement these.
- `P-soft-upgrade` stays right after `P-tool-diet`; no dependency changed.

## 4. The shim entry and its fallback (SU-shim)

`ddflow-mcp` is the shim (`ddflow/mcpshim/shim.py`): it holds the client's stdio connection, answers `ping` and, from a fresh interface snapshot, `initialize`, `tools/list` and `prompts/list` without starting a worker, and forwards everything else to a worker child (`python -m ddflow.surfaces.worker`) over the `ddflow.mcpshim.proto` frames. A worker that stops costs the calls it was serving a typed error (`error.data.ddflow.code`: `worker_lost`, see below, `worker_unavailable`, `incompatible_worker_proto` restart your agent), never the connection. A `worker_lost` tool call (`tools/call`) carries `outcome: "unknown"` and `retry: false`: the tool may have done its work before the reply was lost, so check the item (`ddflow_show`) before repeating it. The shim does not know which tools only read, so it says this for every tool. Any other method, or a call that never reached a worker, carries `retry: true`. The limits are the `[mcp]` knobs `shim_restart_max`, `shim_restart_window_s`, `shim_hello_timeout_s`, `shim_drain_timeout_s`, `shim_retiring_max`, `shim_retire_max_s` and `shim_max_line_bytes`, which the worker writes into the snapshot.

**Fallback to the previous in-process entry**, one line: set `DDFLOW_MCP_SHIM=0` in the MCP server's environment (the client config's `env`), or point the client at `python -m ddflow.surfaces.mcp`. The shim then replaces itself with that entry on the same stdio. Use it if the shim misbehaves with a client; the `ddflow_help` fallback note and `ddflow doctor` name it.

## 5. Hot-swap of the worker (SU-drain)

`ddflow/mcpshim/swap.py` replaces the worker under a live connection: (1) the new worker starts and says hello (`shim_hello_timeout_s`; a worker that is silent or speaks another protocol major is killed and the **old worker keeps serving**, the swap reports `new_worker_not_ready` or `incompatible_worker_proto` and the shim is not marked fatal); (2) the shim makes the new worker current, so every later request goes to it; (3) the old worker is retired (`ddflow/mcpshim/retire.py`): it gets `drain`, finishes the calls already sent to it and exits. A worker that still serves a call after `shim_drain_timeout_s` is NOT killed: it keeps running until its last call is answered, while further swaps go ahead. It is killed only when it owes no answer and does not exit within `shim_drain_timeout_s`, or when a call has kept it for `shim_retire_max_s` (default 6 hours, the longest a gate run may ask for); only then do its remaining calls get a typed `worker_lost`. A gate or merge call runs inside its worker, not in a detached process, which is why the worker must outlive the swap.

At most `shim_retiring_max` (default 3) retired workers keep serving at a time, because each can hold gigabytes. At that cap a busy worker is not replaced (`too_many_retiring`): it stays current and serves new calls on the code it started with until one of the others is gone; an idle worker is always replaced. When the client disconnects, all workers together get one `shim_drain_timeout_s`.

A worker asks for a swap with a `notifications/ddflow/swap` note, which the shim consumes (it never reaches the client); `hot_swap(shim)` returns what happened (`ok`, `old_pid`, `new_pid`, `old_digest`, `new_digest`, `digest_changed`, and one of `drained`, `killed`, `retiring`). Only one worker is started at a time (`swap_in_progress`); retiring an old one does not count. A request picked for the old worker in the instant before the switch is answered as a retryable `worker_error`.

**Stale source (B183a60f80a).** The shim remembers what the `ddflow` package's python files looked like (`mcpshim/stale.py`: path, mtime, size) just before each worker started. Before every request it forwards to the worker (`mcpshim/fresh.py`, at most every `stale_check_every_s`, default 2) it compares them with the files now; on a difference it hot-swaps the worker first, so the call runs on the new code. A swap that cannot bring up a worker on the new code answers a structured `worker_stale` error (`retry: true`) and does NOT run the call on old code; the one exception is the `shim_retiring_max` cap above. `[mcp].on_upgrade = off` turns it off (snapshot limit `stale_swap`). A shim registers the stamp its worker started on in `.ddflow/local/mcp-servers/<pid>.json`; `ddflow doctor` notes a running shim whose source changed, an agent config that still starts the legacy in-process `python -m ddflow.surfaces.mcp` (it never notices a change), and a missing `ddflow-mcp` script in the Python environment (`uv sync` adds it from pyproject).

Not done here (SU-upgrade-integration owns the operator surface that triggers a swap on demand, and the one-version schema grace for a changed tool schema, R-soft-claude-listchanged).

## 6. Announcing a changed interface (SU-announce)

`ddflow/mcpshim/announce.py`. After a hot swap whose new worker reports another interface digest (`digest_changed`), the shim decides, from the client's capability (`mcpshim.clients.capability`: a `subscriptions/listen` opt-in, then observation, then the table), what to say; the decision is stored in the swap result as `announce` (`announced`, `capability`, `verdict`, `restart_notice`, `reason`).

- **Legacy revisions**: `notifications/tools/list_changed` and `notifications/prompts/list_changed` (prompts best effort: few clients re-list them). Workers behind the shim declare `listChanged: true` for tools and prompts at `initialize` and `server/discover` (resources stay false); a worker run without the shim (`DDFLOW_MCP_SHIM=0`) keeps `false`.
- **2026-07-28**: the shim itself answers `subscriptions/listen`: it sends `notifications/subscriptions/acknowledged` first (carrying `io.modelcontextprotocol/subscriptionId`, the request id, and only the types it agrees to: tools and prompts), keeps the request open, and sends a notification only on a stream that asked for that type. A modern client that never listened is sent nothing (a legacy notification would be an unrequested type). `notifications/cancelled` ends a stream. A listen with `toolsListChanged: true` is itself the negotiated `honours` signal.
- **Cache convergence**: a 2026-07-28 `tools/list` from a worker behind the shim carries `ttlMs = [mcp].tools_list_ttl_ms` (default 30 s, replacing the fixed hour) and the interface digest in `_meta["ddflow/interfaceDigest"]`.
- **Clients that ignore it** (table `ignores`) are not announced to: verdict `hard`, `restart_notice: true` (the text of `mcpshim.notice`, wired by SU-upgrade-integration). **Unknown** clients ARE announced to (the only way to observe them).
- **Debounce**: a burst of swaps is coalesced into one notification per type: a quiet period (restarted by each request) bounded by a maximum wait; Cline 0.3 s / 2 s, opencode 0.1 s, default 0.1 s / 1 s.
- **Observation state machine** (`Observations`; D-soft-upgrade-capability): unknown -> `honours` (observed) after ONE `tools/list` re-fetch within `[mcp].observe_timeout_s` (10) of the notification; unknown -> `ignores` (observed) only after `[mcp].observe_silent_sessions` (2) silent notifications in DIFFERENT sessions; a later re-fetch overrides. A re-fetch after the window also overrides (the short ttl makes a cache-expiry re-list look the same: accepted, `honours` is the safe reading). A handshake probe is never a gate: its result may only be stored as `probe-silent`, which is no verdict. A verified or source table row is never overwritten by silence (a contradiction is logged). **The persisted store** (`mcpshim/clientstore.py`, file `.ddflow/local/mcp-clients.json`, git-ignored): one row per (client name, version) with the observed `state` (`honours`, `ignores`, `probe-silent`), its `basis` (`observed`, `listen`, `probe`), the random ids of the sessions that were notified in silence and the day it was written. This is what lets two silent notifications in DIFFERENT shim processes accumulate, so `unknown -> ignores` can fire; the version in the key means a new release of a client is learned afresh. Privacy: names, versions and counters only (no titles, capabilities, paths or message text; control characters are stripped and the strings cut). Bounds: at most `[mcp].observe_cache_rows` rows (64; the oldest are dropped), a row expires `[mcp].observe_cache_days` days (90) after it was last written, 20 sessions per row, a file over 256 KiB, unreadable or of the wrong shape is ignored and replaced by the next write; writes are atomic (a temporary file, then a rename), serialised across shim processes by a lock directory next to the file (a writer that cannot get it within about a second writes without it and never removes the holder's; a lock untouched for a day is cleared) and never raise. `observe_cache_rows = 0` keeps nothing on disk (this process's sessions only).

Knobs (`[mcp]`; file, `ddflow config`, and the config action of the existing MCP setup family): `announce_list_changed` (true), `tools_list_ttl_ms` (30000), `observe_timeout_s` (10), `observe_silent_sessions` (2), `observe_cache_rows` (64), `observe_cache_days` (90). `announce_list_changed = false` is the off switch.

Not done here: the restart-notice footer on tool results is not wired (SU-upgrade-integration reads `swap result["announce"]` and `Announcer.unacknowledged`); listen streams are not closed with a `SubscriptionsListenResult` on shutdown (the transport closes).
