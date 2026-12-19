# Swarm refill and the control-session tick

`ddflow dispatch --json` returns `dispatch@2`: one bounded action list for the control session.
Each action has a stable id, permission mode, lane/item, evidence and the exact CLI/MCP call.
The control session performs recover/complete/resume/refill/verify inside the configured caps and
relays approval, park and stop questions through the operator's chat. ddflow itself starts nothing.

    ddflow dispatch --json                    # all monitor, steer/park and ready-next actions
    ddflow --json dispatch --tick             # also audit once per semantic fingerprint
    ddflow dispatch --since '<fingerprint>'   # unchanged=true and no repeated actions
    ddflow dispatch --pause                   # drain: no new recover/resume/refill
    ddflow dispatch --resume                  # clear the recorded drain flag

Only lanes the caller controls are actionable; peers are read-only. A descriptor's delegation,
loop and keepalive capabilities describe what a harness offers, but native session resumption and
a daemon schedule are never assumed. An unknown capability stays unavailable, and the exact
ordinary claim route remains the generic fallback. The queue, cursors and leases work offline.

Useful operator prompts:

- "Run the dispatch tick, relay its person questions, and perform its auto actions inside caps."
- "Start the ready items it names through my harness's own delegation mechanism."
- "Change the per-pass cap to four; require approval before parking."
- "Show the foreign lanes without resuming them."

Knobs live under `[dispatch]`: `enabled`, `actions_max`, `act.<verb>`, `resume_per_lane_h`,
`launches_per_h`, `verify_window_s`, `next_check_s` and `send_max_chars`. Set them in the normal config file, with
`ddflow config <key> <value>`, or through the existing config MCP route. The hard stop is the
operator file `.ddflow/local/dispatch.stop`; dispatch refuses while it exists and never removes it.

See `docs/ddflow/dispatch-actions.md` for the schema and concurrency/idempotence guarantees.
