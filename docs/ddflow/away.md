# Going away: a window in which agents need not ask

While you sleep, an agent that needs your approval waits. An **away window** lets agents do a few named
things without you, from a start to an end you choose. You open it with one answer in chat. It ends by
itself, and `ddflow away end` ends it at once.

It is off until you switch it on. No command or setting an agent has opens it; what an agent with
write access to your files could still do is under [Limits](#limits-stated-plainly).

## Use it

Switch the feature on once, on your machine, and name your time zone if the machine's is not yours:

```console
$ ddflow config away.enabled true --local
$ ddflow config away.timezone Europe/Sofia --local
```

Then tell your agent: **"I'm away until 07:30, plan it"**. It runs `ddflow away plan --until 07:30`,
which writes nothing, and shows you what would be allowed. When you agree it runs `ddflow away open
--until 07:30`, which puts one question to you. You pick **Open the window**, the agent records the
answer (`ddflow approvals attest ID`) and opens the window (`ddflow away open --approval ID`).

| You want | Command |
|---|---|
| tonight, from now | `ddflow away open --until 07:30` |
| later tonight | `ddflow away open --from 23:00 --until 07:30` |
| a weekend | `ddflow away open --for 60h` |
| every working night | `ddflow away open --from 22:00 --until 07:30 --days mon,tue,wed,thu,fri` |
| see what is open, and what it allowed | `ddflow away status` |
| end it, and all its coming nights | `ddflow away end` |
| read what happened | `ddflow digest --away`, or tell your agent: "what happened while I was away?" |

Over MCP the same is `ddflow_session` with `action=away` and `op=plan|open|end|status`.

You can ask for a window ahead of time: nothing is allowed before its start. A repeated window has a
last day, 30 days on by default (`repeat_max_days`), which the question names.

## What a window allows

The **conservative** profile (the default) lets agents re-record generated pin files and take over items
whose agent is gone. The **standard** profile adds one more delta review, accepting a check that is red
only from tests that already fail on the base, and completing an item over a check that could not run.
Each is a [standing rule](approvals.md#standing-rules-off-by-default-but-one) with its own conditions,
which ddflow checks each time. In a window each answers once for the same item and target (`max_uses`).
The rules need not be in `[approvals].policy`: the window arms the ones it names, and no others.

**Never allowed, in any profile or setting:** skipping a failed review, completing over a failed test
run, a high-risk (T3) command, an install, a push, publishing, a stress test. Those wait for you.

`ddflow approvals log`, `ddflow doctor` and the brief name the window and count what it allowed.
`--approval request` always asks you, window or not.

## When you are back

`ddflow digest --away` (MCP: `ddflow_view` with `action=digest`, `away=true`) reports on the last window,
also one that is still open or was ended early. It fits on a phone: what was shipped, what waits for you,
what cannot be undone, main's state and what is not done, a line or two each. `--all` gives the whole
report, in six parts:

- **what the window allowed**: how often each of its rules was used, and how often it may be.
- **shipped**: what was completed or merged. A check that failed, was cut short, could not run or was
  skipped proves nothing, and is named. Tests left to main's whole run are told apart: the item "waits for
  main's whole run", and once one that holds it has passed, it is "proven by main's whole run" with the
  commit. A run that fails makes them failed.
- **needs you**: what waits for you, with the default and the command; what came up in the window is
  marked NEW and stands first.
- **decided for you**: every act that something other than you approved, first those that no command takes
  back, then by what approved them (each rule of the window, a standing rule, the retry rule, ddflow
  itself), each with how to undo it. Items completed over an unmet condition and skipped gates follow.
- **health** now: main, the lanes, failed jobs.
- **not done, and why**: what was worked on and is not finished, and the requests nobody answered.

A part says when it is empty, and says so differently when it could not be read. The report writes nothing
and marks nothing as seen. `--since 8h` reports on any other time, window or not. It cannot yet show alerts
sent to you while you are away (OD-sinks), decisions taken by their default (AWY-provisional), or be written
to a file (OD-export); its last line says so.

If a standing window was open as well, a rule both of them allow is counted under the away window.

## Times

Times are in your zone, and the question and every report name it. When the clocks change, a time that
is missing or comes twice is read so that the window never starts early or ends late; one that lies
wholly inside that hour does not open that night. A window may last
at most 72 hours; `max_hours` lowers that. Lowering a limit also applies to a window already open;
raising one adds nothing to it.

A new window replaces the one before it for good: if you repeat a window every night and then open
another, ask for the nightly one again afterwards. If you set `[away].days`, `--days once` still asks
for a single window.

The 24-hour [standing window](approvals.md#standing-rules-off-by-default-but-one) of a chat approval is
separate. If both are open, each allows what it says with its own limits, and `ddflow away end` ends
only the away window.

## Limits, stated plainly

- **Only an answer in the agent's chat opens a window.** ddflow finds it in the transcript the chat
  program wrote. An answer at a terminal leaves no record that an agent could not have written itself,
  so it opens nothing.
- **The transcript is a file of the agent's own user.** An agent that forges one there can open a window,
  as it can forge any chat approval ([limits](approvals.md#limits-stated-plainly)).
- **The transcript has to stay.** If it is deleted, or ddflow's wording of the question changes in an
  upgrade, the window ends and you are asked again.
- **Ending a window does not stop work.** Agents keep what they hold; they only have to ask again. To
  stop a lane, run `ddflow stop` in it. Draining all lanes at the end needs a drain mode, which ddflow
  does not have yet (DX-drain-mode, then AWY-end-drain).
- **Not yet part of a window:** files it must not touch (AWY-pool), a cost limit (AWY-budget), decisions
  by default (AWY-provisional).

Settings: `[away]` in `ddflow config --explain`. An agent's change to any of them needs your approval.
