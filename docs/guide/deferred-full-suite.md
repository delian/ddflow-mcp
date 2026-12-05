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
lock. After a merge leaves its request, the merge starts the scheduled run itself, detached, when one is
due and the suite slot is idle (one at a time per checkout, claimed by a marker holding its pid);
`ddflow ci deferred --run` starts it by hand or from cron. A tick from brief, session start and
complete is still to come. `[ci].full_suite_bug_max` bounds the bugs one
failed run files; the failures of files left out are named in the first.
