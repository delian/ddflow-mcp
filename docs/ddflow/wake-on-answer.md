# The asker is woken when its ask is settled

A lane that filed an approval or a question learns what became of it: approved, denied, answered,
withdrawn, revoked, expired or superseded. The event log is the truth; what is owed is derived from
it and the clock, so it does not matter which channel the person answered through.

## How it reaches the lane

One inbox message of reason `approval` per ask and outcome (only ddflow sends that reason). It names the request and the next
command, never an answer's text. The marker that keeps
it to one is written after the send, so a process that dies between the two sends it again. A lane reads it at its next `wait`, `watch`, `heartbeat` or
`brief` -- the same on every harness. A standing rule's answer to the lane's own call, a request the
lane withdrew itself and an approval it already spent send nothing.

## A lane that already ended

A supervised lane (`ddflow spawn`) that ended its run with the item unfinished cannot read an
inbox. It is resumed (`ddflow spawn resume`, same session, identity and worktree) and told there,
when the answer is given, or at the end of its run if the answer landed while it was still running.
Every refusal of a resume applies (`[spawn].enabled`, `max_resumes`, template approval, caps); it
is reported to whoever answered, in the lane's registry entry, and the message stays pending. A lane
that was stopped, crashed or hit a quota is not resumed for an answer: whoever answered is told so,
with the command. A resume made this way counts against `max_resumes` like any other.

An expiry appends no event. A running lane notices it in its own `wait` or `watch`; an ended lane
is resumed for it by the control session's `ddflow wait --asks`, or by the next command that
settles any ask.

An agent ddflow did not start (a harness's own subagent) cannot be resumed by ddflow: its
controller resumes it under the same identity, and it reads the message then.

## Settings

| setting | default | |
| --- | --- | --- |
| `[wake].approval` | on | send the message at all |
| `[wake].approval_reasons` | every outcome | which outcomes send it |
| `[wake].approval_window_s` | 86400 | an ask settled longer ago is history |
| `[wake].resume_ended` | on | resume an ended supervised lane |

Change one with `ddflow config wake.approval false`, the config file, `DDFLOW_WAKE_APPROVAL`, or
`ddflow_configure` over MCP.

## Cost and scope

No daemon, no polling loop of its own, no network. Nothing is added to a prompt unless there is a
message. The inbox and the sent markers are local (`.ddflow/local`), so a lane on another machine is
told by that machine's next command once the events have reached it.

## Ports and adapters

No new port: the event log, the clock (`adapters/clock`), the inbox (`services/inbox`), the lane
registry and `spawn resume` are reused. Layers: `services/approvals/wake` derives and sends; `api/ask_wake` resumes.
