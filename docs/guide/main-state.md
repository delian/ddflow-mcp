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

When the repository has a GitHub remote and the authenticated `gh` CLI is available, the check
also reads the newest completed GitHub push workflow run per workflow for the exact main head.
A failed run makes main **red** even when the local evidence is green or unknown, and a bug of
the same workflow closed earlier does not clear it. `ddflow merge` (and `ddflow main --file`)
files one bug and fix task per failed workflow before the hold, so the repair can land; the
views that only read file nothing. Workflows are told apart by their id, not their name.
A completed remote success
proves nothing about the tests (the workflows may only lint or package): it neither turns main
green nor ends a failed local check. The read is read-only and bounded by `watch.timeout_s`.
An offline/unavailable answer, an unfinished run, or a non-GitHub repository adds no evidence,
so local development and other forges keep their existing behavior. This fresh lookup runs when
local evidence is not already red for `ddflow main` and merge decisions; generic `status`, `brief`
and the operator-queue digest deliberately use local evidence only, keeping those read-only views
offline and bounded. Results are deliberately not cached while remote runs can change state.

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
ids never make the working branch red. The bug filed for a red is named by its check or failing
test ids, not by branch, so two branches failing the same ids share it: closing it for one clears
the other (`B-redstate-bug-identity-per-branch`).

Known limits of the standalone run, each filed: a skipped covering test beside a passing one is
accepted (`B-redproof-skipped-covering-test`; the change's own tests may not be skipped); a purely
numeric branch name makes the GitHub queue question unanswerable, so it holds
(`B-redproof-github-numeric-branch`); GitLab's answer reads only the merge-train setting and may
hold a merge that could land (`B-redproof-gitlab-train-prereqs`). An explicit `hold` or `warn` you already set is kept; only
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
(`-m ''`): a test the project's own filter would deselect has not been verified. Using a file the
red test also uses is not by itself a reason to hold.

**When the covering tests cannot be narrowed** (a hub or core module, `conftest.py` or other test
infrastructure, an unknown file type, an unreadable import graph) the named tests run first and then
the whole suite, the command as written, on the same merged tree, queued for the host's suite slot
and under its worker limit. It passes when every failure is one already red on the target. A known
red test that the change owns or reaches covers it: whether the change causes it cannot be told, so
the merge is held and says so. A new failure, a failure that cannot be named, a suite that
stops at its first failure, times out, is partial or could not run holds too.

**A red that does not cover the change does not hold** (D-promiscuous-tolerate-main-red-2026-12-02).
A failing named test is tolerated, and recorded as `tolerated` in the proof, when it is red on the
target with the same failure text (the digest the target's suite record keeps; a record or run with
no text compares nothing and does not claim a new failure) and it is neither a test the change adds
or modifies nor one that reaches the change: a changed, declared or directly or doubly imported
test. An always-run guard and a pick by a shared string are named, but they do not reach the
change, so such a guard red on main with the same failure no longer blocks every merge.

**A fix does not wait for the other reds** (Bb5f5792407, `[merge].fix_known_red = tolerate`). For an
item that fixes a bug, the standalone run compares failing sets: the tests it declares as targets
(the test files it adds or modifies, and the test files its `globs` name) must pass, a failure that
is not a known red with the same failure text holds, and any other known red is named as `tolerated`
and does not hold, even where the change reaches it. A fix for a red ratchet therefore lands while
other reds are open; a change that adds a failure is still held. `hold` restores the rule above.

**A red is re-run before it blocks** (MR-red-confirm-before-enforce, `[merge].red_reconfirm_tries = 1`).
When main is red only because a post-merge check failed (not a whole-suite record, not a remote
workflow), `merge` first re-runs that check on exactly the commit it failed at, detached from the
moved target, at most the knob's number of times per failing commit (a count of recorded re-runs,
never the clock). A pass is recorded as a `ci.result` of scope `reconfirm` newer than the failure:
the red ends, the merge line reads "red not reproduced", and the normal rules apply. A repeat
failure confirms the red and it blocks as before; a run that could not happen (tool missing,
timeout, host busy) clears nothing and is reported as `unavailable`, never as a confirmation. It
has its own bound of the same size, so it does not spend the real tries; once that is used the red
stands, named unverified, with the command to run it by hand. Merges racing on one red never run more than the knob's number of confirming re-runs: each claims
its attempt atomically under the events lock before it runs. A re-run that dies before finishing
keeps its claim until `2 * knob + 1` later merges have waited on it, then it is written off as
abandoned (recorded, in neither bound) and the next merge re-runs: that is the one case where a
commit sees more than the knob's re-runs, because a dead re-run cannot be told from a slow one. `0` turns re-running off. It applies on any stack and
for any agent, since it re-runs the project's own post-merge command.

The merge is also held when a test of the change fails, when a changed code file has no covering
test, when the command is unset or does not run pytest, and when a run is unavailable, times out, is
partial or no test passed. A change of documents only (`[gates].doc_globs`; a `.py` file is never a
document) with no covering test lands, recorded as `documents-only`: "documents only, nothing to run", even
where an always-run guard is declared. A document a test reads is run like any other change. A project whose tests are not pytest is
therefore held on a red branch, as under `hold`.

The run's source, target and merged tree, its tests, command, counts and result are printed as
merge progress and returned as `red_proof`; the full output is kept under `.ddflow/runs/`.

With `[flow].integration = "pr"`, opening a request lands nothing. Before ddflow itself asks the
forge to merge at `pr sync` (`pr_merge = "on_approval"`) it runs the same tests for the request's
current head against the base's tip on the remote, so a newer head is run again; a tip that cannot
be read holds, and a base that moved during the run is run again at the next sync. The forge takes
no expected base, so a commit reaching the base between that check and the forge's merge is not
seen; nor is one reaching a local target between the same check and `git merge`. `pr_merge = "auto"` is not requested while the base is red: the forge would merge later,
past any run. One requested while the base was green is allowed to stay with the forge even if the
base turns red before it merges (an operator decision). On a red base ddflow asks the forge whether merges into it go through a merge queue (or merge train)
and does not merge there: the queue would land the head later, on a base no run has seen. A forge
that cannot be asked holds too. A merge a person makes on the forge is theirs.

`UNKNOWN` at a resolved head means no red was established (no suite record, or a post-merge check
that did not run tests), so no policy applies. A target that cannot be resolved is different: every
mode refuses rather than treating it as green.

Loosening the knob (towards `allow`) needs the operator or an approval they answered; tightening
it is free.

Prompt examples: "is main green?" is `ddflow main` (over MCP the `main` object of `ddflow_status` (`ddflow_view` with `action=status`), which has the state, the owner, the fix task and the new failing ids; `--file` and `--full` are CLI only);
"let merges through while main is red" is `ddflow config merge.when_main_red warn` (the operator's to run or approve) (over MCP
`ddflow_configure`).

