# What a selected ci run takes

[Back to the front door](../../README.md)

A selected run (`ddflow ci run`, the unit_tests gate, `ddflow tests --item`) takes the tests
a change reaches instead of the whole suite. It picks a test when it is a changed test, imports a
changed module (one or two hops, never through a hub), is named after a changed file, declares
`GOVERNS` for a changed path, spells a changed identifier or lists a changed package, and, since
`[gates].unit_tests_reads_index = "on"` (default), when it **reads** a changed path.

## Tests that read a file

A test opens a doc, a template, a golden snapshot or the README by its path, never by an import,
so a change to one selected no test, and two red mains came through that: a driver doc edited
without its packaged copy, and README rows past the line budget. The reads index lists, for
every test source and without running anything, the repository paths it reads:

* a path expression over the ast: `ROOT / "docs" / "x.md"`, `Path("a/b")`, `.joinpath`,
  `os.path.join`, `open(...)`, `.glob` and `.rglob`; `ROOT` and any other name is followed to its
  assignment (`Path(__file__).resolve().parents[1]` is the repository root); a parametrized
  argument or a loop over literals reads each value; a run-time tail (`f"{kind}.toml"`) reads the
  directory it is joined to;
* a string literal that holds a `/` and is spelt as a path;
* the golden snapshot a test owns: `tests/**/__snapshots__/test_x.ambr` for `test_x.py`.

A change selects the tests whose read is that exact path, a directory above it, or a pattern
that matches it, each with the reason `reads <path>`. Left out on purpose: a bare top directory a
scanner walks (`ddflow`, `tests`, `ddflow/**/*.py`), which is a scan (below), and a
path built entirely at run time. A path read by more tests than `[gates].unit_tests_max_files`
keeps the ones that name it most exactly and the rest are reported as cut, never dropped silently.

A test can also ask for a file by its bare name: `resolve("review_user")` reads
`templates/prompts/review_user.md`. So a changed data file inside a Python package (a template, a
descriptor) selects each test that holds its name without the ending as a whole string, with the
reason `asks for <path> by its name`. When more tests than `[gates].unit_tests_name_max_tests` do,
it is a word and not a name, and selects none of them.

The index is cached by the digest of each test's source in `.ddflow/local/cache/test-reads.json`
(a warm build parses nothing; a cold one is a few seconds on this repository).

Switch it off for the project with `ddflow config gates.unit_tests_reads_index off`, for this
machine with `--local`, per run with `DDFLOW_GATES_UNIT_TESTS_READS_INDEX`, or over MCP with
`ddflow_configure`. Prompt example: "do not select tests by the files they read" is that command.

## The first checks

A change that breaks a static rule (a file one line too long, a constant nobody listed) fails its
run whatever the other tests say. `[ci].preflight` names the test files of such rules, by glob, and
every `ddflow ci run` runs them first, on the branch merged with its base:

```toml
[ci]
preflight = ["tests/test_file_size_ratchet.py", "tests/test_*_layout.py"]
```

- A failing test that the base is shown to pass, or to fail with another text, ends the run there:
  ci is failed, and no other test has run.
- A failure the base has too, with the same text, is named and stops nothing.
- Any other failure stops nothing either (the base does not have the test, or could not be asked):
  the run goes on, runs the check again and is failed by it.
- A check that gives no answer (it does not import, it holds no test) is said and stops nothing.
- Neither is a pass: such a file runs once more among the later stages, and the run's outcome counts
  it as it counts any other check.
- Files that passed are not run again by the later stages of a selected run. (A whole-suite run is
  one command, and runs them with all the rest.)
- They run within the time of the run (`[ci].timeout_s`, or `--timeout`), and it pays for them.

Name only what is quick: these files run in every ci run, before anything else. The list is empty by
default. It takes test files only: a cheap check that is a command (`go vet`) cannot run first yet. In
`tree_guards_command` it is part of every run, but after the tests, so it does not end a run early.

## A selection over the budget is not a pass

`[gates].unit_tests_max_files` (default 100; 0 = no bound) bounds how many of the reached test
files a selected run takes, nearest to the change first. A run that left reached tests out has not
tested the change, so it is never recorded `passed`:

* `ci`: when its tests pass, the gate is `partial` and the item awaits the scheduled whole-suite
  run (`[ci].full_suite_interval_s`), which settles it to passed or failed and files a bug for
  what it finds. The gate's reason and `ddflow gate status` say `N test file(s) reached, R run,
  C cut`; the evidence has `reached`, `selected`, `cut` and the cut files. Nothing is to be run
  again: `gate status` names the next gate that is still owed. With the scheduled run off
  (`full_suite_interval_s = 0`) there is no later run to owe them to and the whole suite runs.
* `unit_tests`: it is `covered` by the ci run only when every reached test ran there. After a ci
  that awaits the scheduled run it awaits that run too; otherwise it runs the tests past the
  budget as well.

A whole-suite ci on this very tree that is `partial` only because the base fails the same tests
(baseline-red) is not run a second time by `unit_tests` either. The gate then has ci's outcome:
`partial`, never `passed`, and it is accepted or not on the measurement ci made. A test that failed
in `unit_tests` after that ci is run again all the same.

Beside the tests the change reaches, `ci` runs the test files that failed for the most items before,
whatever those changed: `[ci].failed_before` of them (default 20; 0 = none). They catch what breaks
far from the change, and they come on top of the budget. One place in `[ci].failed_before_new`
(default 5; 0 = none) goes to a test file added lately. A change that reaches more than the budget
then runs the nearest `[ci].failed_before_keep` percent of it (default 50), and the tests it changes
or that declare `GOVERNS`; one within the budget still runs all it reaches, so its pass is a whole
one. The run's `why`, its evidence (`failed_before`) and `ddflow tests` say how many files there are
and how many are above the budget. With too few failures on record to fill the places, what there is
is added and no reached test is given up. With no budget (0) the run takes all it reaches and these
files.

Raise the budget to test more before a merge (`ddflow config gates.unit_tests_max_files 300`),
lower it to leave more to the scheduled run.

## A wide change needs one whole-suite run before it merges

Some changes are too wide to merge on a partial or a deferred run: if they break something, main
is red until the scheduled run finds it. Two settings say which; both are off unless the project
sets them, and only a person may change them.

* `[ci].wide_change_paths`: globs of the widely used entry points (setup, upgrade, the shared
  `conftest.py`).
* `[ci].wide_change_cut`: a change that leaves this many or more reached test files past the
  budget, or that reaches every test (a hub). 0 = not measured.

`ddflow merge` refuses such an item until its `ci` gate has passed on the whole suite (or is
partial there only because the base is red too), whether or not its pipeline has a `ci` gate:

```
ddflow gate run <id> ci --full
```

Run it once, on the final commit, through the host's suite slot. Every other `ci` run of the item
keeps its normal selection, and every other change is deferred as before.

## The guard tier: the contract tests every selected ci takes

Some tests break on a change nothing they import shows: the README's line budget, a driver doc
and its packaged copy, a golden snapshot, a tool's wire-shape row, the session-start token
ceiling. Each red main of 2026-11-21/22 added one such test to a hand-kept list afterwards. The
**guard tier** is that list, derived, and every selected run takes it whatever the change reaches:

* the **declared guards**: `[ci].always_tests` globs and any test module with `ALWAYS = True` at
  module level (a new guard needs no list edit: declare it in the module);
* the **automatic joiners**: a module that reads a generated or shared file (the README, docs,
  templates, goldens, fixtures: the reads index above) or declares `GOVERNS`, whose every test
  was measured at most `[ci].guard_test_max_s` (1.0 s), cheapest first, while the tier fits
  `[ci].guard_budget_s` serial seconds (default 1200, the sum of the per-test times
  `.ddflow/local/durations.json` measured; 0 = declared guards only). A module no run measured never joins: a missing time is not a zero.

Under the default budget no declared module is left out; one costing more than the whole budget alone is left out with the message (the slow tier), and every
module the budget or the per-test cap left out is named with why. `ddflow ci run --list-guards`
prints the tier, what each file cost and what was left out; `guard_tier` in the ci gate evidence
carries the counts. `tests/test_guard_tier.py` fails when the declared tier alone outgrows the
budget and names the dearest modules to move to the slow tier (drop `ALWAYS = True` or the glob,
and the whole-suite runs take them).

What a guard costs is judged by runs of the file as it is on the main branch now:

* Its figure goes **down** only after three unthrottled runs since the file last changed there. It is
  then the median of those runs. Until then the last figure stands, so neither an edit nor one lucky
  run makes a guard look cheap.
* It goes **up** at once while there are fewer than three such runs: a dearer run counts, and so does
  a dearer median of the runs of all versions. With three or more, it follows their median.
* A run that does not say which version of the file it timed counts for the current one. With three
  runs of the current version, runs of other versions no longer matter.

After a guard was made cheaper, the tier therefore stays dear until three such runs are recorded. The
listing says so: "judged with the runs of all versions of the file, each with fewer than 3 usable
runs since its file landed" names the guards that still wait. A declared guard that no run has timed
has no cost at all: `tests/test_guard_tier.py` then skips and names it. It passes only when every
declared guard has a time and they fit the budget together.

A run on a busy host says little about cost: when all lanes together use up the CPU quota of their
cgroup, the same test takes several times as long. Each run records the share of its time in which
that happened, and from `[ci].guard_throttled_from` on (default 0.005; 0 = every run counts; a person
changes it) its samples are left out while a guard has others. A guard with throttled samples only
still counts, by those. The listing and the evidence say how many samples were left out.

Prompt example: "how much does the always-run tier cost?" is `ddflow ci run --list-guards`;
"cap the tier at ten minutes" is `ddflow config ci.guard_budget_s 600`.

## Scans: tests that read a whole top directory

A test that globs `ddflow/**/*.py` (or lists the tree with `os.walk`, `git ls-files`, `git grep`)
imports nothing a change touches. Declared `ALWAYS` or named in `[ci].tree_guards` it always runs;
one that is neither used to run in no selected ci, and main went red with every gate passed. Such a
scanner is now found from its source, also when a shared helper module does the scanning, and
runs beside the guard tier **when a file it scans changed**, whatever it costs and outside
`guard_budget_s`. `.ddflow/` files wake none.

* The ci gate evidence names what ran (`guard_tier.scans`) and its measured serial seconds
  (`scans_s`; `scans_unmeasured` names those no run has timed); the unit_tests gate, covered by
  that run, counts them as run.
* A scanner too dear for that says so in its module, `SLOW_SCAN = "why"`. It then runs in the
  whole-suite runs only, and `guard_tier.scans_left_out` names it with the reason on every run whose
  change would have woken it. `[gates].unit_tests_reads_index = "off"` leaves them all out, named too.
* `ddflow ci run --list-guards` prints every scanner and what it scans.
* `guard_tier.left_out_tests` names the first 20 modules the guard tier itself left out, with why.

Not seen: a scan whose directory is only known at run time. `tests/test_ci_always_guards.py` fails
for a test that spells a package scan this does not see: declare it `ALWAYS = True`.

## The tree guards: checks of the whole merged tree

A guard that scans the repository (layering, file size, module splits, descriptor parity) imports
nothing a change touches, so no selection picks it, and it is too slow for the per-test cap above.
It is declared as data, and every selected ci run takes it on the merged tree (the base plus the
branch), after the selected tests and the guard tier:

* `[ci].tree_guards`: globs of test files, narrowed through the project's test runner. `auto`
  (default) is the set ddflow ships for a Python project, where a name that matches no file adds
  nothing; add your own beside it, `["auto", "tests/test_my_layers.py"]`;
* `[ci].tree_guards_command`: one command, run as written. `auto` (default) is the project's own
  lint and format hooks (pre-commit ids `ruff`, `ruff-check`, `ruff-format` at pre-push) over every
  file. A failure of the command is no test failure, so it is never accepted as baseline-red.

Both empty: no tree guards. A stack whose runner cannot be narrowed to files names its guards in
the command:

```toml
[ci]
tree_guards = []
tree_guards_command = "go vet ./... && go test ./internal/arch"
```

A whole-suite ci run (`--full`, `tests_scope = "full"`) runs the lint hooks over every file itself,
so only the guard tests and a guard command of the project's own run after it. The guard tests always
run as their own stage: a suite's selection, fail-fast and test paths decide what it really ran, and
its command line cannot prove a guard did. An explicit `[ci].command` may be anything, so everything
runs after it. A fail-fast in the test command is lifted for the guards; one that cannot be lifted,
or a command that only collects, makes the guard check unavailable.

A check that cannot run, times out or runs no test makes the ci run `unavailable`, never passed.
The evidence counts them as `tree_guards` (the checks, files and tests), outside `guard_budget_s`.

Exit 0 alone is no pass either. When pytest prints an `INTERNALERROR>` line, or its progress ends
below 100% of the tests it collected (a parallel worker can break on its last test and still leave
exit 0), the run is `unavailable`: in every command gate, each stage of a ci run, the scheduled full
run, the check after a merge, and a regression proof. The numbers stay in the record of every run,
passing ones too: `tests` in a gate's evidence, and under each stage of `ci_run.conditions.stages`,
with `counted`, `collected` (or `counted_percent` when the run fell short) and `internal_error`.
A run that stops early for a reason of its own (`--maxfail`, a failed test) keeps its outcome, and
deselected tests are not missed.

A test command that is pytest, or a `unit_tests` command in a project that uses pytest, must show
pytest's own results: without them the run is `unavailable`. The reason names a plugin that replaces
the display and how to switch it off (for pytest-sugar, `-p no:sugar`).

What cannot be counted is said. The tests of other runners (go, jest, make) are not counted yet, and
ddflow does not guess from a `pre-commit` file what a hook runs: a hook whose output shows pytest's
results is counted, one that shows none is not (pre-commit hides what a passing hook printed, but
for the calls ddflow writes itself). There the exit code decides, the record says `not_counted`, and
TESTS NOT COUNTED stands in `ddflow gate status`, in the closing report and, on a line of its own,
in the answer of `ddflow merge`.

`ddflow merge` runs the same checks on the tree that would land, because main may have moved since
the item's ci (or the merge queue's run). It skips them when a recorded run passed the same checks
on that same tree. A failure main shows
too, with the same text, is named and does not count; the outcome is recorded on the item as
`tree_guards`. `[merge].tree_guards` says what a failure does:

| value | effect |
|---|---|
| `warn` (default) | the branch lands and the progress lines name what failed |
| `refuse` | a failure, or a check that gave no answer, refuses the merge with the next command |
| `off` | the checks do not run at merge |

The checks run before the merge takes its turn in the checkout. When another lane lands code in
between, they did not judge what would land: `refuse` then refuses the merge and asks to run
`ddflow merge` again, which checks the branch with the main there is now, and `warn` lands it and
says so. A commit of the event log alone does not count. A recorded pass that excused a failure of
main's covers a later merge only while main is the one it was judged against.

What they cost here (192 cores, 2026-12-10): 13 files and 498 tests in 58 s at 13 workers, after
14 s of lint and format hooks over every file. One after another the tests are about 3 minutes, and
four files are most of it (`test_architecture_guards.py`, `test_repo_is_generic.py`,
`test_arch_interfaces.py`, `test_arch_deps.py`); two single tests of about 40 s set the floor, so
more workers do not help. Without those four files the tests take about 10 s.

Prompt examples: "which checks see the whole tree?" is `ddflow ci run --list-guards`; "stop a merge
that breaks one" is `ddflow config merge.tree_guards refuse`.

## What a run ran under

Every `ddflow ci run`, passing or not, records under `ci_run.conditions` in the `ci` gate's
evidence what a later comparison of two runs needs:

* `python`: the interpreter of the tree's venv (`.venv`, or `UV_PROJECT_ENVIRONMENT`; absent when
  there is none);
* `load_per_core_start`, `load_per_core_end`: the host's one-minute load per core before the
  checks and after the last stage;
* `stages`: for each stage (`hooks`, `selected`, the guards), its `wall_s`, `cpu_user_s` and
  `cpu_sys_s`. The whole-suite command ddflow puts together runs the slow manual hooks after the
  pre-push stage: each is a stage of its own, by its hook id. A `[ci].command` of your own is one
  stage, `hooks`, unless it is only `pre-commit run` calls joined by `&&`.
  A test runner can add figures of its own: each line `ddflow-measure: {"idle_s": 3.5}` it prints (a
  JSON object of names and numbers, the line at most 2000 characters) is kept under the stage's `measured`,
  the first 20 of a stage. Other lines of that kind are ignored; none changes a verdict;
* `check_seconds`: how long each pre-commit check took, by its hook id;
* `pycache_files`: how many compiled files the ci gate's private bytecode cache held, for each
  Python version.

A figure that cannot be read is left out, never guessed. The worker counts granted to each stage
are under `ci_scope.workers`.

## Which change broke a test

When a run over several merged changes fails, `ddflow bisect` says which change did it:

```console
$ ddflow bisect tests/test_report.py::test_totals --cmd 'pytest -q {tests}' --members v1.4..main
```

Only the failing tests are run (several ids comma-separated), never the suite, on subsets of
the first-parent commits of the range: the commit before it plus the chosen changes, in a
throwaway worktree. A merged item's commit is named by the item. A failure is run twice before
it blames anyone, and `--max-runs` bounds the runs. Only the answer `found` names culprits and
clears the others. A change that only adds (or moves) the failing test, without which it is not even there, is named as `context`: it is neither a culprit nor cleared. `undecided` (a subset cannot be built without a change left out),
`not_reproducible` (flaky), `cap_reached` and `unavailable` leave every change a suspect;
`preexisting` says the tests already failed before the range. The command must run pytest.
This is a terminal and ddflow-internal operation: it has no MCP parameter (it runs tests for
minutes).

Prompt example: "which merge broke test_totals since v1.4?" is the command above.

## Other test runners (`[test_runner]`)

ddflow reads the project's configured ci / unit_tests command through the `TestRunner` port
(`docs/ddflow/adapters/test_runner.md`), so the promiscuous main-red proof, the member bisect
(`ddflow bisect --members`) and the gate baseline are not pytest-only. With `kind = "auto"` (the
default) the command decides: pytest, `go test`, `cargo test` / `cargo nextest run`, `jest` /
`vitest`, `ctest`. Anything else is declared:

```toml
[test_runner]
kind = "junit"                       # a runner that prints (or `cat`s) JUnit XML
match = '\brun-suite\b'
narrow_command = "{command} {ids}"   # {ids} joined, {ids_regex} escaped and joined by |
pass_regex = '<testcase [^>]*/>$'    # one match per passed test: a run that counted none verified nothing
```

A command no kind recognises has no per-test reading and is recorded unavailable (never passed).
A runner that cannot be made to run on after a failure (`unlimited_failures` empty and a
`stop_pattern` or `stops_by_default` that applies) is judged partial. Selection by import graph is
Python's; other stacks run the whole suite until a `covers` map exists.

For a mixed stack, configure the complete suite as one compound command, for example
`uv run pytest -q && go test ./...`. Selection never discards one side of that command to narrow
another, and a non-Python test file path is not substituted for the test id its runner expects:
either case falls back to the configured whole suite, so a document's non-Python reader test runs.

## A test id the base does not have yet

A member probe over a base that predates a new test treats the absent id as neutral where the
runner can prove it absent. Where the runner can list ids (pytest's `--collect-only`, a preset's `go test -list` or
`ctest -N`, or a `[test_runner].collect_command` you declare), the listing proves absence: an id
the finished listing does not name is absent, except a child of a listed id (a Go subtest), which a
listing cannot decide. A runner with no listing command keeps the run itself as the judge, and a listing that did not finish leaves
the probe undecided rather than guess.
