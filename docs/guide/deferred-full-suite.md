# The deferred whole-suite run

Merges stay fast: where an item's `ci` or `unit_tests` would take the whole suite, the merge does
not wait for it. Each such merge leaves a request, and main shows `unknown, full run pending (N
merges, due within T s)`. One scheduled run tests the head once for every merge awaiting it, at the
first idle moment once `[ci].full_suite_interval_s` has passed since the last run (default 14400;
0 turns the deferral off) and at the latest `[ci].full_suite_max_wait_s` after the oldest request
(default 86400), even when the suite slot is busy.

The suite is the project's own `unit_tests` command, read through the `[test_runner]` adapter, so
it is the same for Python, Go, Rust, JavaScript, C++ or a mixed stack: the adapter says whether the
run may stop at its first failure (and lifts it), which test ids failed, and whether a run can be
narrowed by id. A pass settles every covered merge.

**A failing test is first run again** at the same commit. One that then passes twice alone is flaky:
the run names it and files a bug for it (one per test, or a sighting on the open one). Up to
`[ci].full_suite_flaky_max` (5) flaky tests do not hold the merges back: they settle as if the run had
passed, except a merge that added or changed one of those tests, which waits. More flaky tests than
that settle nothing. The setting decides what counts as green, so an agent needs a person's approval to
change it. A test that fails again is a real failure and keeps main red.

**A real failure is traced through main's own history**, in at most `[ci].full_suite_probe_max` test
runs: for each failing test, the first waiting merge main fails it at (about 7 runs among 120 merges).
Nothing is built by cherry-pick. The merges before the first failure are passed, a merge a test starts
to fail at is failed when its parent commit still passes, and the later ones wait for the next run. A
failure that a commit nobody waits for brought blames nobody. A bug is filed per failing
test file naming the suspects. A runner that cannot narrow by id, a result that does not repeat in the
search, an unavailable run, a pass that ran no test, a failure the runner cannot name: every covered merge
stays awaiting and all are named as suspects. The order is the one in which the merges landed on main, never that of
their requests; a merge that cannot be placed there, or a result that does not repeat, leaves the search
undecided. Nobody is passed on a guess, and a run that settled
nothing for some merge (unavailable, or failed with no culprit found) is not rerun until
`[ci].full_suite_backoff_s` (0: a quarter of the interval) has passed since it ENDED; the max wait
does not override it, so an overdue request never starts the next whole suite back to back. The reason it gave (a temp folder over its cap, a
scratch tree that could not be made) is in the run's output, `deferred.log` and a `ci.result`
event (stage `deferred`, status `unavailable`). The tick of the next merge or completion starts that retry once the backoff
ends whenever a request has waited past `[ci].full_suite_max_wait_s`, outside the tick's stage budget.

**When the search cannot decide.** A result that does not repeat, a test that already failed before the
oldest waiting merge, a commit whose tests could not be run, or a spent budget clears and blames nobody,
and the run's `why` says which. The runs that gave no answer are listed with their commit and reason.
It is bounded by `[ci].tail_chars`,
redacted, written into the bug's evidence, and `ddflow ci deferred --run` also returns
`blocked_probes`.

**One bug per red file.** A run that finds a test file still failing does not file it again: it
adds a sighting to the open bug of that file (the evidence becomes this run's, with its suspects;
`sighted` in the result names the bugs) and files only the files that have none. A file's open bug
is one an earlier run filed for it, else any open bug naming one of its failing test ids. A file
whose bug was closed as fixed or invalid and fails again is a new bug. `[ci].full_suite_bug_max` counts new bugs only.

**When the tests stop failing.** Every run that passed or failed also credits the open bugs it
filed earlier whose named tests all passed in it (`bug.run_passed`: the commit and the run). A test
that was skipped, deselected or not collected did not pass, nor did one whose file has another
failure, and a runner that reports no per-test pass credits nothing (pytest is asked for a junit
report; cargo, ctest, TAP and junit output are read, and go's when one package ran: a go failure is
recorded without its package, so several packages cannot be told apart). After `[bugs].close_after_passes` such
runs (default 3, at least 2, 0 = never) the bug is closed as `stopped_failing`: it failed at one
commit, passes at another, and no fix was identified. Its fix task leaves the queue, but while
somebody holds that task, or it has a worktree or a landed fix, the bug stays open. A failure
after a pass, or a pass on the very commit that failed, marks the bug flaky: it stays open until it
is fixed. A failure after the closure reopens the same bug with a new fix task. The run's result
names them (`closed`, `reopened`, `held`, `uncredited`). `ddflow bug stopped-failing` (MCP:
`ddflow_bug` action `stopped_failing`) lists the bugs and the runs each still needs; with an id it
closes that one on the same recorded evidence, and refuses without it.

**What it keeps of the output.** A run that did not pass writes its whole output to
`.ddflow/runs/_ci/ci-deferred-output-<time>-<pid>.log` (`[ci].keep_log`, redacted and bounded like
the other ci logs; `ddflow ci log` lists it). The path is in the run's result (`output_log`), in the
covered items' gate notes and in every bug the run files. Each bug's evidence also carries the
failure text of its own tests (their reasons and failure sections, or the end of the output for a
runner that has neither; at most `[ci].tail_chars` characters, redacted), the head tested and the
load average, so a load flake can be told from a real red. These bugs carry no repro bundle: it
would describe the filing process, not the failed suite.

`ddflow ci deferred` lists what awaits a run and says whether it is due; it never starts it.
`ddflow ci deferred --run` (MCP: `ddflow_ci` action `deferred`, `full`) runs it now, or says which
run is already going (exit 2).

**What defers.** Where a change would take the whole suite only because the selector cannot narrow
it (test infrastructure, suite configuration, an unknown file type, a hub) and the deferral is on,
the item's `ci` runs the always-run guards now and records itself PARTIAL ("awaiting the scheduled
run"), never passed; a failing guard is a failure like any other. A partial of this kind is settled
for completion and merge while it awaits. An explicit `[ci].command`, `--full`, `tests_scope =
"full"`, a change git cannot describe, and a project with no guard to run in its place keep the
whole suite. Only such an item requests a run when it merges (requests are also rebuilt from the
awaiting gates if the store is lost; a red-main proof that defers the suite of an item whose `ci`
did not run leaves a `deferred_run` partial on the item for the same rebuild, `ci` untouched; the record names the landed sha and only a run that settled that sha settles it, and
a record that cannot be written is said at merge). The run records the real outcome of each covered item's `ci`
gate: passed, or failed for the merge the member search blames; one it could not decide stays
partial and awaiting.

**What starts the run.** The lazy tick of `merge` and `complete` starts it, detached, when one is due
and the suite slot is idle; `ddflow ci deferred --run` and `ddflow schedule tick` start it by hand or
from cron. Nothing else does: `brief`, a session start and the listing never start it, however long it
is overdue. Where nothing merges or completes for long, let cron call one of the two commands. A command that starts it says so on stderr, with the process and its output
file; `DDFLOW_SCHEDULER_TICK=off ddflow ...` keeps the tick of one command from starting it. A merge that
itself leaves a request asks at once, with or without the tick, and says what came of it. The tick starts
it only in the checkout whose own merges await it: never in a copy of that checkout, nor in a clone
that only read the requests from the log. On a machine that only runs tests, call
`ddflow ci deferred --run` or `ddflow schedule tick`, which start it anywhere.
One run at a time per checkout, one started by hand included: a claim marker names the run's pid, host,
start time and the process's start identity. A claim of a live process on this host holds for as
long as it lives (a recycled pid has another start identity); a damaged marker, or a claim whose
process cannot be checked, holds only for the CI command's budget (`[ci].timeout_s`, or the longest
request wait when that is unlimited). `[ci].full_suite_bug_max` bounds the bugs one
failed run files; the failures of files left out are named in the first.

**Who the run is.** The started run belongs to no lane: in the log it is `deferred-run`, and it takes
neither the name nor the temp folder of the lane whose merge started it, so that lane may clean its
folder at any time. Its temp files are in `.ddflow/local/tmp/deferred-run` (or below `[tmp].root`), and
it commits its own events when it ends (`[log].commit_events`). A run started by hand is the caller's.

**What a run settles.** The gates left to it, on a completed item too: the item was completed on the
promise of that result, so a merge the search blames ends with a `failed` gate on an item that is
already complete, and a bug names it. A request is one landing (item and commit): an item that landed
again while the run was going keeps the request of its new landing. A request is dropped only once its
result is on record; a result that could not be recorded is named in the run's answer
(`not_recorded`) and stays owed.
