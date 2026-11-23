# RESUME LANES: what a new control session does about lanes it can resume

After a restart every harness subagent is gone; the repository, the worktrees, the leases and the
log are not. A new control session used to rebuild by hand which lanes were dead, under which
identity, with what prompt, and which belonged to another live control session. The session-start
surfaces now print that as ONE plan, built from what ddflow already records (RS-session-start-resume;
it extends D-autodrive-answers and D-orphan-recovery and adds no decision).

## The plan

`services/resume_plan.py` is a pure, bounded fold. One row per lane that holds an unfinished item:

| class | meaning | the move |
|---|---|---|
| `RESTARTED_BOOT` | the owner died with a machine restart (its recorded boot id is not this boot) | adopt, then relaunch |
| `DEAD_OWNER_ORPHAN` | the owner's process is gone on this boot (or silent past `[lane_owner] ttl_s` on another host) | adopt, then relaunch |
| `LEASE_EXPIRING` | no owner on record, the agent stopped, its lease still runs | resume under the same name before the lease lapses |
| `FINISHED_UNMERGED` | every gate before `merge` done, commits ahead of the base | `ddflow merge <item>`; merging asks first |
| `DIRTY_TREE` | the lane's tree holds uncommitted files (or could not be measured) | inspect it first (`git diff main`), never resumed unattended |
| `PEER_LIVE` | the owner is alive in another control session | listed read-only; never taken |

A row carries the lane identity, its item, the class and why, the owner epoch, the exact adopt
command (`ddflow lanes adopt <lane> --epoch N`, a fenced compare-and-swap: see `lane-owner.md`), the
command that resumes it under the SAME identity (`DDFLOW_AGENT=<lane> ddflow lanes brief <lane>`)
and an excerpt of its directive: the recorded launch directive (`ddflow lanes directive`), else the
harness transcript's first user record (marked unverified), else a pointer to `lanes brief`. A
lane this session adopted in `auto` stays in the plan, marked adopted, until its lease shows a sign of
life, so the launch text outlives the brief that first printed it.

ddflow cannot spawn a harness-native subagent. The section names the calling harness's own agent
primitive (its descriptor's `[orchestration] dispatch`) and the control session launches the lane:
prompt = the directive, identity = the lane name, first act = a heartbeat.

## Where it shows

- `ddflow brief` and the SessionStart hook (`ddflow hooks session-start`): a `## RESUME LANES (N)`
  section inside the RESUME slice at the top, never cut by `session.brief_max_tokens`.
- `ddflow status`: one line, `N lane(s) can be resumed: ddflow lanes resume`.
- `ddflow lanes resume` with no lane (MCP: `ddflow_lanes view=resume`, no `lane`): the plan, every row,
  nothing written. With a lane it is that lane's resume answer, as before.
- The managed instruction block (CLAUDE.md / AGENTS.md, `ddflow adopt`) tells the agent what to do with it.

## The mode: `[recovery] session_start`

- `propose` (default): the section is printed; the agent asks the operator ONE question (resume all,
  pick, or leave) and then runs the printed rows. Each listed lane is recorded once as a `lane.resume`
  event (`outcome` `proposed`).
- `auto`: the control session adopts every takeable lane (`RESTARTED_BOOT`, `DEAD_OWNER_ORPHAN`,
  `LEASE_EXPIRING`, owner decidably dead) itself and prints the launch text. Inside the caps
  `[dispatch] resume_per_lane_h` (2 per lane per hour) and `[dispatch] actions_max` (8 per pass).
  Every lane gets a `lane.resume` event (`started`, or `skipped` with the reason). A restart that
  took more than `[recovery] ask_lanes` (3) lanes is asked about once even in `auto`. Merges, a dirty
  tree, an owner that cannot be checked from here and any live peer are never taken. Nothing is
  signalled and no process is started.
- `off`: nothing is printed or recorded.

A second control session opening at the same time reads the owners again: a lane the first one just
adopted is now a live peer's, so it shows `PEER_LIVE` and is never resumed twice (the owner epoch is
the compare-and-swap). A dry-run probe (a hook that only reads) writes nothing.

## Configure it

Four ways, one declaration: the `[recovery]` keys (`session_start`, `max_rows`, `directive_chars`,
`ask_lanes`, `window_s`) and `[dispatch] actions_max`, `resume_per_lane_h` in a config file;
`ddflow config recovery.session_start auto`; the MCP view above; and a prompt such as "when I open
a session after a restart, resume the dead lanes without asking" (it sets `recovery.session_start`
to `auto`) or "which lanes can be resumed?" (it runs `ddflow lanes resume`).
`ddflow config --explain recovery`. The restart operations are in `docs/guide/operations-restart.md`.
