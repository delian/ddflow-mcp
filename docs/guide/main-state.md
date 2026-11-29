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

`[merge].when_main_red` has four modes:

- `promiscuous` (default): land only when the changed paths and an exhaustive, repository-size-
  bounded test-reach selection prove the change unrelated to every new failing test. Directly changing a failing test,
  changing a file that reaches it, unknown paths, a post-merge-check-only red, and cut, hub-limited
  or unreadable reach evidence are held. Files requiring whole-suite scope, unreached always-run
  guards, subprocess/dynamic execution routes in a red test's static dependency or `conftest.py`
  graph, and a source branch not checked out at the supplied source path are also unknown, never
  certified unrelated from the primary checkout or an empty selection. Proof and landing use one
  immutable source SHA, so a commit arriving during selection cannot ride the earlier approval.
- `hold`: refuse every merge that does not fix the red working branch.
- `warn`: land the branch and name the red working branch.
- `allow`: land under the explicit person-approved operator policy without a red warning; merge
  progress still records the red state and the effective `allow` policy as evidence.

The merge records the effective policy and its overlap decision in progress output for CLI and MCP
callers. Existing explicit `hold` and `warn` settings remain valid and are not rewritten by upgrade;
only the default for an unset knob changes to `promiscuous`. Known-red ids never make the working
branch red.

Proof runs in a throwaway detached worktree of that SHA, so concurrent worktree edits cannot alter
its graph; primary and back-merges use the same final SHA, including a separately re-proved
merge-time document-refresh commit.

`UNKNOWN` at a resolved head means no red working branch was established (no suite record, or a
post-merge check that did not run tests); it does not activate a red-branch merge policy. A target
that cannot be resolved is different: there is no head or reliable red/overlap evidence, so every
mode refuses rather than treating an unavailable target as green.

Prompt examples: "is main green?" is `ddflow main` (over MCP the `main` object of `ddflow_status` (`ddflow_view` with `action=status`), which has the state, the owner, the fix task and the new failing ids; `--file` and `--full` are CLI only);
"let merges through while main is red" is `ddflow config merge.when_main_red warn` (over MCP
`ddflow_configure`).

