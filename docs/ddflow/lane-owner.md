# Lane owners: who controls each lane, and taking over an orphan

A restart (the host, a container, the user manager) kills every harness subagent at once and
leaves the repository, the worktrees, the leases and the log. A new control session then needs to
know which lanes are still managed and which are orphans to take over. A lane's OWNER is the
control session whose command claimed it (harness subagents share their parent's session). It is
recorded in the log, not guessed (RS-owner-epoch; it extends the lease and the lane ledger rather
than duplicating `XA-spawn-lineage` and `AD-lane-chain-ledger`).

## The record

`ddflow claim` writes one `lane.owned` event (`[lane_owner] record_on_claim`): the lane, the
owning control session, its process instance (host, boot id, pid namespace, pid and process
start time), the coding agent it is (`harness`, from the owner process's name or the harness's
session variable, "" when neither says), the clone, the session's controller id
(`controllers.md`) and an epoch. ddflow discovers the session through the harness descriptor. If the
harness offers no session discovery, set `DDFLOW_COORDINATOR` in the environment before
launching ddflow or its MCP server. ddflow uses that declared id and checks the launch parent's
process start time. With no usable launch parent (PID 0/1, as in some container process
topologies), it uses the declaring process's own observable identity instead, still as
declaration-only evidence, rather than leaving ownership unrecorded. An unreadable launch
parent above PID 1 still leaves ownership unrecorded.
When a valid harness session later identifies the same process, ddflow retains the declared
coordinator's name and uses the verified process on subsequent claims.
The first owner is epoch 1; another owner instance claiming the lane takes the next epoch; the
same instance claiming again writes nothing, and the same session in a new process life only
refreshes the instance at the same epoch. The owner's heartbeat is the lane's own: a renewal of
one of its leases. An MCP `ddflow_claim` with `as_agent` records the named agent's lane under the
server's coordinator. `[lane_owner] record_on_claim = false` disables those owner events, never
the doctor notes that name unfinished lanes with no owner on record.

## See the owners

`ddflow lanes owners` (MCP: `ddflow_lanes view=owners`, or `ddflow_view action=lanes view=owners`)
lists, orphans first:

- `orphan`: the owner is DECIDABLY gone, with no heartbeat to wait out: the boot id changed
  (the machine rebooted), or on this host and pid namespace its pid no longer exists, is a zombie
  or has another start time (a re-used pid). An owner that cannot be checked from here (another
  host or pid namespace, for example a container restart) is an orphan only once its heartbeat is
  older than `[lane_owner] ttl_s`, and the row says it was not decided.
- `unowned`: a lane holding a lease with no owner on record (claimed before owners were
  recorded, or by a command under no session).
- `mine`: this control session owns it. `peer`: another live session does.
- A declared owner with only launch parent evidence appears as an undecided `peer`. The parent
  may be a short-lived command wrapper. The original coordinator can resume using its declared
  identity. For an operator decision, `ddflow show <id>` identifies the current lease holder and
  `ddflow recover --plan --item <id>` shows the available recovery actions.

A lane whose owner is dead and which holds no unfinished lease is a finished lane, not an orphan
(`--all` lists it). Rows are cut at `[lanes] fleet_max_rows` and say how many were left out.
`ddflow doctor` names lanes that hold unfinished leases without a recorded owner, whether or
not owner-event recording is enabled.
`services.lanes.owner.orphans(...)` is the same list as a short Python read, the seam the
session-start resume (`resume-lanes.md`) builds on.

## Which dead lanes the automatic pass frees

The background recovery pass (`[recover].trigger_max_actions`, started by a session start and
`brief`) expires a lapsed lease on a clean tree only when the lane's latest owner record, no
older than the claim, proves its process dead on this host and pid namespace and names its
coding agent. With `[recover].owners = "own"` (the default) that agent and clone must be this
one's; with `"any"` any agent's. Every other lapsed lease is only proposed: the pass lists it
with the reason in `.ddflow/local/recovery-trigger.log`, and `ddflow recover --all --plan`
shows it. A live peer, another host or pid namespace, an owner known only as a launch parent and
a lane with no record or no agent on record are never taken. Explicit `ddflow recover --apply`
is not narrowed by the knob.

## Take an orphan

`ddflow lanes adopt <lane> --epoch N` (MCP: `view=adopt lane= epoch=`) is a compare-and-swap on
the owner: it writes epoch N+1 for this session only if the lane is still at epoch N, decided
under the log's append lock, so of two control sessions that read the same epoch only one wins
and the other is told the epoch moved (exit 3, nothing written). It also writes a handoff note
(`DDFLOW_AGENT=<lane> ddflow lanes brief <lane>` resumes the lane under the same identity).

- A dead owner is taken at once; without `--epoch` the swap is on the epoch read now.
- An owner that cannot be checked from here is taken only when its heartbeat is stale AND you
  pass its epoch (you looked). Launch-parent evidence alone is not proof that the declared
  coordinator died: a different coordinator cannot adopt through this stale-heartbeat/epoch route.
  The declared coordinator resumes using its declared identity; another coordinator follows
  `ddflow recover --plan --item <id>` for an operator decision.
- A live owner is not an orphan and is not taken, and adopt never signals or stops a process (a
  harness session is the coordinator itself; stopping it is the operator's act). The one exception is a stalled owner (a paused or hung process, the case fencing exists
  for): alive but with no sign of life for `[lane_owner] ttl_s`, it is taken when you pass its
  epoch, and the new epoch fences it if it ever wakes. A lane with no owner on record that holds a live lease needs `--epoch 0`.

The swap is atomic within one clone's log (the append lock). Two clones that adopt the same lane
before they see each other's events both write epoch N+1; once the logs merge the later record is
the owner and the other session is fenced from then on, but until they merge both may have acted,
so adopt from ONE control clone (the primary checkout).

## Fencing

A write by a control session that owned the lane at an older epoch is refused once another
session owns it (`[lane_owner] fence`: `refuse`, the default, or `off`): the lane's
`heartbeat` and `claim` say which session and epoch own it now. The old owner may come back from
a pause (the Kleppmann case) and must not keep acting as the lane. A stranger that never owned the
lane is not fenced, and a session that owns it by id is not fenced by its own older record.

A claim under a lane name whose latest owner is ANOTHER control session that is decidably alive
(same host and pid namespace, the process running) is refused (exit 3) instead of taking epoch+1:
the refusal names the owner session and the next call (claim under a name of your own with
`--agent`, or `as_agent` over MCP; or ask that session to release it; `ddflow lanes owners`).
A dead owner's name is still taken over, the same session never conflicts, an owner that cannot
be checked from here is left to `adopt`'s rules, and `[lane_owner] fence = off` checks nothing.
No new key: the same `fence` knob.

## Lane identity inside a lane worktree

A lane that runs ddflow from its own worktree (or a subdirectory) without naming itself acts as the
holder of the one live lease whose worktree contains the directory it stands in
(`services.identity`, source `tree`), never as the tree-derived `host-<item>-<hash>` name that no
lane made; the control checkout is no lane's tree and keeps its derived name. An explicit name
(`--agent`, `DDFLOW_AGENT`, `as_agent`) always wins. The Stop-hook continuation offer to a lane
with a name of its own repeats it in the commands it suggests (`ddflow --agent <lane> claim <item>`).

## Configure it

Four ways, one declaration: the `[lane_owner]` keys in a config file (`record_on_claim`, `ttl_s`,
`fence`, `sessions_dir`), `ddflow config lane_owner.fence off`, the MCP view above, and a prompt
such as "show me which lanes lost their control session and take over the orphans". See
`ddflow config --explain lane_owner`.
