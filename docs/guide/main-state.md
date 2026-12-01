# Main is green, red or unknown

```sh
ddflow main          # exit 0 green, 1 red, 2 unknown (never read 2 as 0)
ddflow main --file   # file the one bug (and its fix task) of a red whole-suite record
ddflow main --full   # list every failing id (the default cuts at [output].max_rows)
```

The state is derived, never stored, from what already records main's health: the newest
complete whole-suite record of `[baseline]` for main's head (or an ancestor at most
`[baseline].max_behind` commits back), and the failed post-merge checks (`[ci].on_merge`).
The failing ids of that record are split against the record before it: an id failing in both
is **known red**, an id failing only in the newer record is **new**; the first record of a
history is its own baseline. Main is **red** when an id is new, or when a failed post-merge
check still has an open bug. A passed post-merge check proves **green** only when it runs the
tests (`on_merge = "full"`); with no record that speaks for the head the answer is **unknown**,
which is a different answer from green.

`ddflow main` names the last verified sha, the failing tests, the owner item (the one merged
between the two records when exactly one was, else a short suspect list) and the fix task of
the bug filed for the red. `ddflow status` always shows the line, the brief opens with it when
main is red, and the digest lists it as the `red_main` entry. A merge files the bug of a red
suite record once (`Bci-main-red-...`, through `bug found`).

The working branch is the resolved merge target: `[worktree].base_ref` or the repository
default branch, not necessarily a branch literally named `main`.

`[merge].when_main_red` has four modes, strictest first:

- `hold`: refuse every merge that does not fix the red working branch, before any git action.
- `promiscuous` (default): land only when the change's own tests pass standalone (below).
- `warn`: land the branch and name the red working branch.
- `allow`: land without a red warning; merge progress still records the red and the policy.

The fix task of the red's bug and the item that broke the branch merge in every mode. Known-red
ids never make the working branch red. An explicit `hold` or `warn` you already set is kept; only
the default of an unset knob is `promiscuous`.

### The standalone run (`promiscuous`)

The source commit is fixed, merged with the target commit in a clean detached worktree, and the
tests run there. Exactly that source commit lands (on every back-merge too), and the merge is
refused if the target gained anything but ddflow's own log while the tests ran. The tests are:

- the test files the change adds or modifies;
- the tests the selector finds for each changed code file (`[gates].unit_tests_max_hops`,
  `unit_tests_hub_importers`, `unit_tests_name_max_tests` and the reads index; no file budget);
- the always-run guards (`[ci].always_tests` and files declaring `ALWAYS = True`).

They run with `[gate.unit_tests].command` and that gate's timeout, with the marker filter off
(`-m ''`): a test the project's own filter would deselect has not been verified. Using a file the red test also
uses is not by itself a reason to hold. The merge is held when a test fails (one already red on the
branch included, and the refusal says so), when a changed code file has no covering test, when only
the whole suite could answer (a hub module, test infrastructure, an unknown file type), when the
command is unset or does not run pytest, and when the run is unavailable, times out, is partial or
no test passed. A change of documents only (`[gates].doc_globs`) with no covering test is held too.
A project whose tests are not pytest is therefore held on a red branch, as under `hold`.

The run's source, target and merged tree, its tests, command, counts and result are printed as
merge progress and returned as `red_proof`; the full output is kept under `.ddflow/runs/`.

With `[flow].integration = "pr"`, opening a request lands nothing. Before ddflow itself asks the
forge to merge at `pr sync` (`pr_merge = "on_approval"`) it runs the same tests for the request's
current head against the base's tip on the remote, so a newer head is run again; a tip that cannot
be read holds, and a base that moved during the run is run again at the next sync. The forge takes
no expected base, so a commit reaching the base between that check and the forge's merge is not
seen; nor is one reaching a local target between the same check and `git merge`. `pr_merge = "auto"` is not requested while the base is red: the forge would merge later,
past any run. One requested while the base was green stays with the forge even if the base turns
red before it merges. A merge a person makes on the forge is theirs.

`UNKNOWN` at a resolved head means no red was established (no suite record, or a post-merge check
that did not run tests), so no policy applies. A target that cannot be resolved is different: every
mode refuses rather than treating it as green.

Loosening the knob (towards `allow`) needs the operator or an approval they answered; tightening
it is free.

Prompt examples: "is main green?" is `ddflow main` (over MCP the `main` object of `ddflow_status` (`ddflow_view` with `action=status`), which has the state, the owner, the fix task and the new failing ids; `--file` and `--full` are CLI only);
"let merges through while main is red" is `ddflow config merge.when_main_red warn` (the operator's to run or approve) (over MCP
`ddflow_configure`).

