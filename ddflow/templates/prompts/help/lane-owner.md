# Lane owners: who controls each lane, and taking over an orphan

A restart kills every harness subagent and leaves the log, the leases and the worktrees. A lane's
OWNER is the control session whose command claimed it, recorded as a `lane.owned` event with an
epoch (the session id, boot id, pid and process start time), so a new control session can tell the
lanes it still manages from the orphans a dead one left. Read-only unless you adopt.

    ddflow lanes owners            mine, peers and orphans, orphans first (--all: finished lanes too)
    ddflow lanes adopt <lane> --epoch N
                                   take an orphan: a compare-and-swap that writes epoch N+1 only if the
                                   lane is still at epoch N; the old owner's heartbeat and claim are then refused
    ddflow config lane_owner.fence off     do not fence a replaced owner (default: refuse)

An owner is dead when its boot id changed or, on this host, its pid is gone or re-used (no heartbeat
to wait out). One that cannot be checked from here is an orphan only past `[lane_owner] ttl_s` and
needs `--epoch` to be taken. A live owner is not taken, unless it is stalled (silent past the ttl) and
you pass its epoch: the new epoch then fences it. `adopt` never stops or signals a process: a stalled owner
is fenced, not killed.
MCP: `ddflow_lanes view=owners`, `view=adopt lane= epoch=` (or `ddflow_view action=lanes`).

Ask your agent, in plain words:

- "Which lanes lost their control session after the restart?"  (it runs `ddflow lanes owners`)
- "Take over the orphaned lanes and tell me how to resume each."  (it runs `ddflow lanes adopt <lane>
  --epoch <seen>` for each orphan, then `DDFLOW_AGENT=<lane> ddflow lanes brief <lane>`)
- "Stop fencing old owners in this project."  (it sets `lane_owner.fence` to `off`)

A new session sees the lanes it can resume at once: a RESUME LANES section in `ddflow brief` and the
SessionStart hook, one line in `ddflow status`, the whole plan with `ddflow lanes resume` (MCP
`ddflow_lanes view=resume`, no lane). `ddflow config recovery.session_start propose|auto|off` sets what
the session does with it: propose (default) asks the operator once, auto adopts the takeable lanes
inside `dispatch.resume_per_lane_h` / `dispatch.actions_max`, off prints nothing.

- "Which lanes can I resume?"  (it runs `ddflow lanes resume`)
- "After a restart, resume the dead lanes without asking me."  (it sets `recovery.session_start` to `auto`)

More: docs/ddflow/lane-owner.md, docs/ddflow/resume-lanes.md.
