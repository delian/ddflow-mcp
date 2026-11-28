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

While main is red `ddflow merge` of an item that does not fix it is refused before any git
action (`[merge].when_main_red = "hold"`, the default): the fix task of the red's bug and the
item that broke main still land. `warn` lands the branch and names the red. A hold cannot be
forced past: land the fix, or a person sets `warn`.

Prompt examples: "is main green?" is `ddflow main` (over MCP the `main` object of `ddflow_status` (`ddflow_view` with `action=status`), which has the state, the owner, the fix task and the new failing ids; `--file` and `--full` are CLI only);
"let merges through while main is red" is `ddflow config merge.when_main_red warn` (over MCP
`ddflow_configure`).

