# Operations: surviving a restart

What survives what on a host that runs ddflow lanes, what `ddflow doctor` now says about the host,
and what to do after a restart. ddflow **only reports**: the operator or the host administrator
applies every host change below (a unit drop-in, `loginctl enable-linger`, a reboot).

Background (2026-11-21): a host reboot, a stop of the systemd user manager and a restart of the
unit hosting the agents each ended every lane. The unit (`claude-rc@<project>.service`) had
`Restart=always RestartSec=10`, so its default start limit (5 starts per 10 s) could never trip: a
failing unit restarted for ever (501 restarts were recorded on 2026-08-24). After the user-manager
stop nothing restarted it for 37 minutes although `Linger=yes`, until the next login.

## What survives what

| Layout | Process-group kill, hang-up, agent or MCP server exits | Restart or stop of the hosting unit (`claude-rc@...`) | Stop of the user manager (`systemctl stop user@UID`) | Reboot or power cut |
|---|---|---|---|---|
| bare `setsid` / `nohup` job | survives | **killed** (same cgroup, `KillMode=control-group`) | **killed** | **killed** |
| `systemd-run --user --scope` unit of its own (ddflow's detached jobs, `[lanes].job_unit = "auto"`) | survives | survives | **killed** | **killed** |
| tmux (or screen) started inside its own scope (`systemd-run --user --scope tmux ...`) | survives | survives | **killed** | **killed** |
| tmux started from a lane's shell | survives | **killed** (it lives in the lane's cgroup) | **killed** | **killed** |
| system service with `User=` (root installs it) | survives | survives | survives | restarts at boot if enabled |
| inhibitor lock (`systemd-inhibit`) | no effect | no effect | not asked | advisory: delays a `systemctl reboot` up to `InhibitDelayMaxSec` (5 s by default), is overridable and bypassed by a hypervisor power-off |

`setsid` changes the session and the process group, never the cgroup: that is why it does not help
against a unit stop. A scope is a cgroup the hosting unit does not own. Nothing short of a system
service survives a stop of the user manager or a reboot; for those the answer is **durable state**:
the event log, leases, worktrees and branches survive, processes and `/tmp` do not. Detached-job
details and the knobs are in [workflow.md](workflow.md#what-a-detached-job-survives).

## What `ddflow doctor` reads (read-only)

`[health].host_checks` (default on) and `[health].host_units` (default `claude-rc@*.service`).
Everything is skipped silently where systemd is absent (a container, macOS, WSL1).

| Finding (dedupe key) | Where it applies | Owner | Next call |
|---|---|---|---|
| `host-linger-off`: `Linger=no`, so the user manager stops at the last logout and does not start at boot | a host with a matching unit loaded | host administrator | `sudo loginctl enable-linger <user>` |
| `host-user-manager-<state>`: `systemctl --user is-system-running` is not `running` | same | host administrator | `systemctl --user --failed` |
| `host-unit-no-restart`: `Restart=` does not restart after a crash | same | host administrator | set `Restart=always` in a drop-in |
| `host-unit-start-limit-never-trips`: `StartLimitBurst x RestartSec >= StartLimitIntervalSec`, so a failing unit restarts for ever | same | host administrator | `StartLimitIntervalSec=10min`, `StartLimitBurst=5` in a drop-in |
| `host-unit-kill-mode`: `KillMode=process` or `none` leaves orphans | same | host administrator | `KillMode=control-group` |
| `host-reboot-required`: `/var/run/reboot-required` exists (packages from `.pkgs`) | wherever systemd runs | host administrator | `ddflow handoff`, then reboot when jobs are done |
| `host-boot-id-changed`: the boot id differs from `.ddflow/local/boot` | wherever systemd runs | agent | `ddflow recover`, then `ddflow handoff` |

Each note reads `host: <what> Owner: <who>. Next: <call> [dedupe: <key>]`. The boot-id check only
reads: the MCP server refreshes the marker at its own start (`observe_boot`), so doctor usually sees
the change only when it runs before any server started after the reboot; the one finding for a
restarted project (lanes that died, files that vanished) is RS-restart-finding's.

Recommended unit settings (a drop-in under `~/.config/systemd/user/claude-rc@.service.d/`):

```ini
[Unit]
StartLimitIntervalSec=10min
StartLimitBurst=5

[Service]
Restart=always
RestartSec=10
KillMode=control-group
OOMPolicy=continue
```

`StartLimitIntervalSec=10min StartLimitBurst=5` bounds a crash loop to five starts in ten minutes
and then stops it visibly (`systemctl --user reset-failed` re-arms it); `Restart=always` alone with
`RestartSec=10` never trips the default limit. Then `systemctl --user daemon-reload`.

Prompt examples: "do not check the host in doctor" is `ddflow config health.host_checks false`; "check
my own unit too" is `ddflow config health.host_units '["claude-rc@*.service", "my-lanes.service"]'`
(MCP: `ddflow_configure`).

## After a restart

1. `ddflow brief` (or `ddflow handoff` for the whole pack) names what is recoverable first.
   A `RESUME LANES` section lists the lanes a new control session can resume: see `docs/ddflow/resume-lanes.md`.
2. `ddflow recover` lists orphaned worktrees and expired leases; resume under the SAME agent
   identity (`DDFLOW_AGENT=<lane>`) so the lease and the lane ledger line up.
3. Detached jobs: `ddflow job list` says `exited ...; parked <time> by SIGTERM; resume: <cmd>` for a
   job a stop reached, `gone ... killed` for one nothing could reach (a power cut, SIGKILL).
4. Gate runs that died are re-run once (never a duplicate while one is alive).
5. `ddflow doctor` should list none of the findings above once the host administrator has acted.

## After a reboot: the lanes end as transient (RS-maintenance-window)

The first `ddflow health --run` after a boot id change writes one `host.restarted` event and ends
every lane the registry still shows running that started before the boot: `lane.ended` class
`transient`, lease released, registry entry ended, nothing signalled. A lease that somebody else
holds by then, or that was claimed or renewed after the boot, stays. `ddflow lanes advise` then
names the resume, under the same lane identity, and `repeat_claims` does not count the claim.
`[restart] settle_lanes = false` turns it off. A user-manager stop without a reboot changes no boot
id and is not covered; the planned maintenance window (a start and an end command) is still open.
