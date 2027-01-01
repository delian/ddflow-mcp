# The lane exit report

`ddflow stop` writes one `lane.exit_reported` event: per item the lane held, its decision
(`completed`, `paused`, `parked`, `left`, `lost`, `kept`), the one-line reason, what a paused
item still owes (approval ids first, then gates; see pause-note.md) and the lane's last step.

`ddflow lanes` shows it under a stopped lane: `exit report: paused T1 (why; owed: ...); last step X`
and the state `stopped (exit reported)`. A lane that could not write one (an agent killed by the
user or the app, an idle timeout) gets a DERIVED line from the ledger: `exit report (derived):
last step <gate or step>, last event <kind>, class <lane.ended class or unknown>; owed: ...`. An
older log has neither and renders as before. The listing is capped by `lease.pause_listed_files`.

No knob and no new MCP tool: the event is data-declared (templates/events/lane.toml), the view
is derived (services/lanes/exit_report.py, pure).

## The closing report

ddflow writes a lane's closing report from the records (operator, 2026-12-29); the model does not
compose it. It is `ddflow report ITEM`, kept as a `[final-report]` session note when the lane
completes, releases, pauses or stops, and it leads the result of a spawned lane
(`ddflow spawn status LANE --result`); the worker's own last message stands below it, marked as
unchecked. It lists every outcome of each gate in order, with the reviewer, commit and reason of a
failed round; reviewers that gave no answer; refused commands and approvals; bugs filed and bugs met
again; and what did not run. A cut list says how much it leaves out.

It says what it cannot know: defects that were seen and not filed, and work outside ddflow and its
hooks.

The launch brief therefore asks a lane for no report. It asks it to file every defect, refusal,
surprise and caveat before it ends, and to add in its last message only what ddflow cannot know.

**Refused commands** are kept in `.ddflow/local/refusals.jsonl` of the lane's machine, never in the
event log, which is pushed (operator, 2026-12-29): a refused verb of the command line or of MCP
(exit 3), a call that was not accepted (exit 1 with a reason and no result), a line with a usage
error, and whatever a guard refuses before it
runs: an edit outside the lease, a protected file, a roborev line, a denied tool. That holds for the
plugin or hook of every lane (opencode, Kilo, Claude, Codex), which all run one check, and for the
hook of a Claude or Codex session. Two answers are no refusals: the exit 1 of a command that only
looks (`show`, `status`, `list` and the like, or any with `--check` or `--dry-run`), and an approval
request that the lane asked for and that was filed. An exit 3 of a look still counts. Secrets, host and home are removed
first, and the file is bounded. The report lists them where that file is. The copy kept in the log
gives their number only, and a report says so when they were recorded for none or a part of the run.
Commands that the forbidden-commands hook refuses are in the log, as before.

**What was refused before the claim** is listed too, marked `before the claim`: the commands of the
same agent that name the item (`ddflow claim ITEM`) before its first lease on it, and the edits
blocked while that agent held no item, after it gave back the last one. What names another item or
was refused of another agent stays out. The lane is not asked about these at its end, and they are
not listed under "Not done": a claim that was refused and later granted needs no answer. The copy in
the log gives their number. An item that nobody holds (merged and not completed, released) is
reported for its last holder.

**A lane is asked about them when it ends.** `ddflow stop`, `ddflow session end` and
`ddflow complete` add, after their answer, each refusal of the run that no record of the lane
settles, with a short id, the likeliest open bug and the command that matches it to that bug or
files a new one. It is an ask: the answer and the exit code stay as they are. A refusal is settled by
a bug that names its id or repeats the refused command or a stretch of the reason, by a task with
its id, or by a note with the id that says why the refusal was right. The report shows for each what settled it, the
written reason included, and lists the rest under "Not done". The command to copy leaves the arguments
of the refused line out, since what is filed is pushed. A stop that the harness makes by itself asks
nobody. A timeout of the harness is no refusal, and ddflow does not see it.

A bug that was only checked with `bug found --check` is kept there too, as a draft, and asked about
until a bug with those words is filed or matched, or a note says why not. The report also names a job
of the lane that ended with exit 2, a helper that could not do its work; a `ddflow` command says that
itself, as the outcome of its gate.

Ports and adapters: no new port. `services/refusals_open` is pure, over the event log and what the
`RefusalStore` port kept; `api/refusal_ask` reads the log and the search index (`infra/store`) as
`ddflow similar` does; `surfaces/cli_parser` and `surfaces/mcp/_refusals` show it.

## A lane that waits with nothing to wake it

`ddflow lanes` adds `needs resume: ...` with the command to run under a lane that waits and has no
registered waker, and `ddflow lanes advise` lists it as a `resume` move. The JSON row has the same
two texts as `no_waker` and `resume_step`. ddflow only shows it: it starts nothing.

- It waits for: the answer to its ask, its own detached job, files another lane holds. An answer it
  has not read, a job that ended after its last event and files that are free by now count as well.
- A waker is: a live `ddflow wait` of that lane, a gate run on its item that still goes, a live lane
  supervisor, a resume on answer (`[wake].resume_ended`), or a park whose condition still stands.
- A stopped lane is listed at once. One that still has its lease is listed after `[lanes].idle_s` of
  silence, or half of `[lease].ttl_s` when that is shorter. A harness can stop a background command
  after a limit of its own; the wait it ran is then gone, and the lane is listed before its lease lapses.

How a run ended still decides: a lane stopped by the operator, a quota or a missing login keeps its
remedy, and the wait is only added to it. A finished item is never listed for its old job or message.

When the lane registry or the wait register cannot be read, the line says `cannot tell what wakes
it: ...` and names no command, and `advise` lists a `check` move, not a `resume`: a supervisor or a
wait may still run. The JSON row then has `waker_unknown`.

ddflow sees only what is registered with it. A lane woken by a monitor or reminder of its harness
is listed too: look before you start a second session for it.

## Ports and adapters

No port. The writer is `api/lifecycle/leaving.py` (the imperative shell, event log); the reader
is pure and gets `now` from the lanes ledger.
