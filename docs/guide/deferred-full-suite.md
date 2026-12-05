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
narrowed by id. A pass settles every covered merge. A failure is attributed by the member search
(`[ci].full_suite_probe_max` bounded probe runs over the covered merges, narrowed by id): only the
merge that breaks a test is failed, the cleared ones are passed, and a bug is filed per failing
test file naming the suspects. A runner that cannot narrow by id, a flaky or unbuildable probe, an
unavailable run, a pass that ran no test, a failure the runner cannot name: every covered merge
stays awaiting and all are named as suspects. Nobody is passed on a guess, and an unavailable run
is retried after a quarter of the interval.

`ddflow ci deferred` lists what awaits a run; `ddflow ci deferred --run` (MCP: `ddflow_ci`
action `deferred`, `full`) runs it now.

Every merge leaves a request (when the deferral is on and a `[test_runner]` adapter reads the
unit_tests command); the requests live in `.ddflow/local/deferred.json`, changed under a file
lock. **What defers.** Where a change would take the whole suite only because the selector cannot narrow
it (test infrastructure, suite configuration, an unknown file type, a hub) and the deferral is on,
the item's `ci` runs the always-run guards now and records itself PARTIAL ("awaiting the scheduled
run"), never passed; a failing guard is a failure like any other. A partial of this kind is settled
for completion and merge while it awaits. An explicit `[ci].command`, `--full`, `tests_scope =
"full"`, a change git cannot describe, and a project with no guard to run in its place keep the
whole suite. Only such an item requests a run when it merges (requests are also rebuilt from the
awaiting gates if the store is lost). The run records the real outcome of each covered item's `ci`
gate: passed, or failed for the merge the member search blames; one it could not decide stays
partial and awaiting.

**What starts the run.** The lazy tick that brief, session start, merge and complete already make
starts it, detached, when one is due and the suite slot is idle; `ddflow ci deferred --run` starts
it by hand or from cron. One run at a time per checkout: a claim marker names the run's pid, host
and start time and holds for the CI command's budget (`[ci].timeout_s`, at least an hour), so a
recycled pid or a dead run never blocks it for good. `[ci].full_suite_bug_max` bounds the bugs one
failed run files; the failures of files left out are named in the first.
