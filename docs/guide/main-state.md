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

- `promiscuous` (default): land only when the branch is proven unrelated to red tests/files;
  overlap or unknown overlap is held and names the evidence.
- `hold`: refuse every merge that does not fix the red working branch.
- `warn`: land the branch and name the red working branch.
- `allow`: land the branch under an explicit operator policy, without a red warning.

Known-red ids never make the working branch red.

Prompt examples: "is main green?" is `ddflow main` (over MCP the `main` object of `ddflow_status` (`ddflow_view` with `action=status`), which has the state, the owner, the fix task and the new failing ids; `--file` and `--full` are CLI only);
"let merges through while main is red" is `ddflow config merge.when_main_red warn` (over MCP
`ddflow_configure`).

