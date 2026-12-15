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

## The other direction: the control session hears of a new ask

When a lane files a new approval or question, the agent that started the lane (its registry entry
or launch directive) and every agent `[wake].subscriptions` lists under `approval` get an inbox
message of reason `approval`. It names the asker, the request and the two commands that put it to
the operator, never the text of the ask.

- A control session blocked in `wait` or `watch` wakes on it. `ddflow wait --asks mine`, run in
  the background, still lists everything open and is the wake on a harness that re-invokes a
  session when a background command exits.
- A harness that cannot be woken shows it at the next `brief`, `wait` or `heartbeat`.
- On a machine with a wake sink, each of them is also woken through `[wake].sink`: `command`,
  `steer` or `inbox`. The stdout sinks `watch` and `monitor` are skipped, because a filing runs
  inside the MCP server, whose stdout is the protocol.

Sent once per ask: filing the same request again returns the first ask and says nothing. A send
that fails is recorded as `wake.failed`; the ask stays listed by `wait --asks`. Turn it off with
`[wake].new_ask = false`. A standing rule's own answer files no open ask, so it sends nothing.

Cost and concurrency: one short inbox file and at most one sink run per ask and reader. Filings
from several lanes at once write separate inbox files, and the `steer` sink appends one line. The
alternative, a second watcher process that polls for new asks, was not taken.

Ports and adapters: no new port. `services/attention_asks` calls the lane inbox
(`services/inbox`), the lane registry (`services/spawn/notify`) and the wake port
(`services/wake/sinks`), whose `command` sink runs through the command runner.
