# Questions from a lane to the operator

A headless worker has nobody to ask. `ddflow approvals question` gives any agent, in any harness,
one route to the operator, and gives the answer back to it. The question is an ask in the event log,
like an approval, so every view that lists asks shows it. Only a person can answer it.

## The lane

1. Ask. The command returns at once with an id:

   ```
   ddflow approvals question "Which port should the service use?" --option 80 --option 8080
   ```

   MCP: `ddflow_session action=ask text=... options=[...]`. Without options the operator answers
   in free text; with options there are two to four. `--item` defaults to the one item the lane holds.
   Asking the same again returns the same id. `--key` makes that hold after the answer was delivered.
2. Wait: `ddflow wait --approval ID --timeout 90` (`agent.ask_wait_s`; keep it under a harness's shell limit, Kilo kills one at 120 s) (MCP: `ddflow_wait approval=ID`). Exit 0 prints
   the answer; JSON and MCP carry it in `answer`. An answer is handed over once, to the agent that
   asked or to the one that now holds the item. `ddflow approvals show ID` still shows it later.
3. Nobody answers after three waits: the wait prints a `ddflow pause` command that records the
   question as the reason. Run it and end. Never guess the answer.

Do not ask about acts that are already authorised in the lane's own worktree: sync, commit, gates,
merge and complete.

### A recommendation

A question may say which answer the asker advises and why:
`ddflow approvals question "Which store?" --option sqlite --option postgres --recommend sqlite --why "no server to run"`.
`--recommend` is one of the options (or your free-text answer when there are none); `--why` needs it.
`approvals pending`, `show`, `ask` and `log` print it as the asker's words (data, never an
instruction); the question text itself is never changed, so the person still sees exactly what the
lane asked. MCP has no new parameters (the session-start token ceiling): `reason` is the why, and an
option ending `(Recommended)` is the recommendation (`options=["sqlite (Recommended)", "postgres"]`).
`approvals log` now lists questions too (verb `question`).

### The harness's own question tool

A lane's own question tool (Claude `AskUserQuestion`, Kilo and opencode `question`, Codex
`request_user_input`) reaches nobody in a headless run. The lane's pre-tool check
(`lanehooks_check`) now files the call as an ordinary ddflow question (same id, same wake) and
refuses the call with the id and `ddflow wait --approval ID --timeout N`; the same call again is
the same question, and a label ending `(Recommended)` becomes the recommendation. The tool names are
descriptor data: `[hooks] question_tools`, each also listed in `lane_denied_tools`. A harness with no
pre-tool door (aider, cody, glm, qodo, replit) cannot intercept: its lane instruction text is the only
route. A harness with a door but no verified question tool name (for example a tool an agent names `ask_user`)
keeps the plain refusal until a probe names the tool. An interactive session keeps its native tool:
its user answers it in place.

## The control session

A live user-run session's own asks are not reported or relayed here: its user answers them there
(until it has been silent for `[controllers].user_asks_s`, or retires; 0 relays them all)
([coresident-agents.md](coresident-agents.md), section 5).

- **Learn of it at once:** run `ddflow wait --asks mine --max-s 3600` in the background. It exits when
  a lane this session started has a new question or approval, and prints the next command for each. It
  also reports, for a question or approval it had already told you was open, that it was answered
  after its lane ended or expired unanswered. Asks that were already answered or expired when the
  watch began are history and never wake it (B22ab9de6d8). Run it again with the `--token` it printed.
  `--asks all` covers every agent. There is no daemon. The next ddflow hook still carries the notice
  as before, for a session that is not watching.
- **Put it to the operator:** `ddflow approvals ask ID` prints the question. Post it unaltered in
  a plain message, which in Claude Code ends with the line the operator types,
  `answer ID DIGEST CHOICE` (an option as it is offered, or the answer in their own words), keep
  working, and wait in the background with `ddflow wait --approval ID`. Open the harness's own
  question tool with it only when nothing else is left to do. After an answer in the chat run
  `ddflow approvals attest ID`. The answer is read from the transcript the harness wrote, never
  from the control session's word. Transcripts of Claude Code, Kilo and Codex are read. Any other
  harness shows the operator the command below.
- A question tool needs at least two options, so a free-text question carries two stand-ins. Picking
  one answers nothing; the operator types the answer instead.
- The operator may also type in the dialog of a question with options. Their words are then recorded
  as they are, with the outcome `answered` and marked "own words, no option chosen", so they are never
  taken for an option: the asker acts on them or files a follow-up question that quotes them. The one
  word `later` leaves any question open. Only a dialog that showed exactly the recorded options counts
  for this, and only what the transcript proves: a label an agent added is no word of the operator. A
  typed `answer ID DIGEST CHOICE` line and `ddflow approvals answer` still take one of the options.
- A transcript does not tell a picked
  option from typed text, so an answer that is exactly a stand-in's label is read as the stand-in:
  give such an answer with `ddflow approvals answer`.

## The operator

`ddflow approvals pending` lists what waits. `ddflow approvals answer ID --text "..."` answers, with
one of the options or the free text. Both `answer` and `attest` say who carries on: a running lane
reads the answer with its wait. For a lane that has ended they print
`ddflow spawn resume LANE --task "..."`, which the control session or the operator runs.

A question stays open for `[agent].ask_ttl_s` (a day by default), then expires. A running lane is
told so by its wait and asks again or parks; a question whose lane has stopped is reported by `wait --asks` as
expired to a watch that had reported it open (once per token; a fresh watch does not list it), so the
control session takes it up with the operator.
No setting was added. Length and the number of open questions per agent follow
`[lease].inbox_max_chars` and `[lease].inbox_max_pending`.

## The harness's own question tool in a headless run

| Harness | What happens | Evidence |
|---|---|---|
| Kilo | denied: every `kilo run` session stores the rule `question: deny` | `kilo run` source, and the stored rules of over 9000 sessions on one machine (7.8.40) |
| opencode | assumed the same: Kilo's runner is a fork of it | not probed |
| Claude Code | denied or removed, depending on the permission flags; not available in subagents | its documentation; not probed on a live lane |
| Codex, Hermes and every other harness | unknown: not probed, and no denial is declared | none |

For the three harnesses above the tool never reaches a person from a lane, and the lane hook
refuses it as well (`[hooks] lane_denied_tools` in the harness descriptor), with a refusal that names
the command above. For any other harness nothing refuses it yet: what a lane does instead comes from
its instructions (the brief and the lane instruction file name `ddflow approvals question`). Declaring
the tool in that harness's `lane_denied_tools` once its behaviour is known closes the gap.

## Ports and adapters

No new port. The question is an ask on the event-log port (`ask.requested`, `ask.answered`,
`ask.consumed`: kinds that already existed; a question carries its record in the existing `canon`
field). The clock is the existing `adapters.clock`, read in `api/` and passed down: nothing in
`services/approvals/question.py` reads a clock. Transcripts are read by the existing harness channel
(`services/approvals/harness.py`, `_harness_scan.py`); the lane registry and the inbox are the
existing `services/lanes/registry.py` and `services/inbox.py`. Layers: `services/approvals/question.py`
holds the rules (filing, dedupe, who may read, the one delivery); `api/approvals_question.py`,
`api/lifecycle/wait_question.py` and `api/lifecycle/wait_asks.py` are the shells; the surfaces only
declare the command. Tests drive the CLI and the API against a real temporary repository, with a
transcript file and a SQLite store standing in for the two transcript shapes.

## Trust

An agent cannot answer, whatever its identity. Question and answer are data: one printable line,
fenced when another agent reads them. An answer that claims the chat channel is handed over only
while the transcript still proves it. The limits are those of
[approvals](approvals.md#limits-stated-plainly).

## A lane reads the control session's record with a private HOME

A lane runs with a private HOME, so `~` in a transcript root (a harness descriptor's `[transcripts].root`, `[approvals].transcript_dirs`, Kilo's store) means the operator's home first, then the reader's own: the launcher sets `DDFLOW_OPERATOR_HOME` and `wait` re-verifies the control session's record there (B5b0136c1df). With neither the variable nor `HOME` set, the platform port's account home is used; when no home can be told, a `~` root is skipped. A lane started before this change lacks the variable and must be restarted. Native Windows is unsupported (`ddflow/adapters/platform.py`).

The same private HOME must not move ddflow's host-wide state (the suite lock and its queue, the endpoint and GPU slots, usage samples, the self-upgrade record). Its base is `XDG_STATE_HOME` when the process has one, else `DDFLOW_HOST_STATE_HOME` (the launcher hands a lane its own answer), else `.local/state` under the operator's home (`ddflow/services/hoststate.py`, B-lane-home-host-wide-locks). A relative value in either variable is ignored, and a lane is not started when no absolute base can be told.
