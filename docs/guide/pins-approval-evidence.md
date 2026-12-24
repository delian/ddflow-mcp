# Pin regeneration requests: what the operator sees

`ddflow pins regenerate --approval request` files an approval for an agent. Before the request is
filed (and only when a NEW request is filed) ddflow computes the diff the regeneration would
write, so the person decides on content, not on a recipe name.

The request shows:

- the work item the agent holds (from its claim; `none held` when it has none);
- a diffstat per pin file and the first changed lines, dealt out one line at a time across the
  changed files so every file shows real lines (`[pins].evidence_lines` bounds the total, each
  line is clipped to `[approvals].reason_chars`);
- the agent's reason, given with `--why` (the top-level version-skew reason never reaches the
  request); it is quoted, untrusted, and not part of the approval's digest.

The approval stays bound to the state of the pin files, never to this text. It puts only the content
the request showed on record (a `pins.regenerated` event with `proved = shown` keeps it): when the code changed in between, the new output
is written but not vouched for, and the merge asks again.

## Ports and adapters

The diff is computed through the `Previewer` port (`ddflow/services/pins_evidence.py`). The default
adapter, `ScratchPreviewer`, copies the tracked and unignored files into a temporary directory
(a symlinked pin becomes a regular file, so nothing is ever written through it), runs the recipes
there and diffs the pin files against the real ones; the real tree is not written. The fake
is `tests/pins_previewer_support.py`: the port is an application-layer one, which the adapters
layer may not import, so its fake lives with the tests. A preview that cannot run (a recipe timed out,
a pin file is unreadable) is shown as `diff unavailable: <why>` and never blocks the request.
`[pins].evidence_preview = false` skips the preview altogether.

## What runs before anyone has consented

The preview runs recipe commands, so it runs them only when the recipes file in the agent's tree
is the primary checkout's own and unmodified (the rule the standing `pins_regenerate` rule also
applies). With an edited recipes file the request says `diff unavailable` and nothing is run. The
scratch copy is not a sandbox: it adds no capability an agent does not already have in its own
tree, and it never writes the real one.

## Derived pins need no request

`[pins].derived` lists the pin recipes (names, `*` globs allowed) whose files are the deterministic
output of code: the README tables, the knob table, default.toml. An agent's `pins regenerate` of a
stale derived pin files no request at all. The recipe's own `check` must accept the result, a
generated region (`<!-- ddflow:begin NAME sha=... -->`) edited by hand is refused, text outside the
region may not change, except the numbers of a count in the prose (the run is undone), and the recipes file must be the primary checkout's own.
A `pins.regenerated` event records it. `[pins].behavioural` lists the pins that record expected
behaviour (golden snapshots, transcripts, result schemas): those, and any recipe in neither list,
still ask a person. A name in both lists is behavioural. The lists are the operator's to edit.

## A behavioural pin nobody approved does not land

A pin's test re-records it when it runs with `DDFLOW_UPDATE_GOLDEN=1` or `--snapshot-update`, and
asks nobody. So an approved `pins regenerate`, or a person's own, records the content it stands
behind (`pins.regenerated`, field `vouched`: each file's git blob), and `ddflow merge` traces every
behavioural pin the branch changed back to such a record (`[merge].unapproved_pins`, default
`refuse`; `warn` lands it and says so). `ddflow complete` asks the same of a branch that was landed
by hand. What the branch got from its base is not counted: a sync, git's own clean merge of the two
sides, and a rebase of a recorded change. Which pins count is the target's recipes joined with the
branch's, read with the primary checkout's configuration.

The way out is the command the refusal names, `ddflow pins regenerate --only NAME --approval
request`, run in the item's worktree. It works on a pin that is already current: the request lists
that content under `ALSO COVERED`, compared with where the branch forked, and the approval puts it
on record. A person runs the same command without `--approval`. A branch re-recorded by an older
ddflow has no such record and is asked once more. A branch landed by hand is judged
against what its base was before: the merge commit says so, else the base's reflog. When neither
does, or the branch is gone and no merge commit shows what it brought, the completion is refused
as unverified. The merge is the control and the completion a backstop: it finds a plain hand
landing, not one after which the branch went on, moved back or was made again, nor a pin committed
to the base directly.

In this repository a test session started by hand to rewrite a recipe's files also stops, naming the
command. That only helps an honest author; the merge is the control.

## Behavioural pins by policy, and the pin diff in review

The standing rule `pins_snapshot` (off by default; add it to `[approvals].policy` and
`pins.regenerate` to `[approvals].standing_verbs` in the local layer) answers a request to
re-record ONE behavioural pin when the preview diff is small (`[pins].snapshot_max_lines`, default
20 changed lines), every changed file is inside the globs of the one item the agent holds
(`[pins].snapshot_in_globs`, with `[pins].snapshot_extra_globs` beside them) and the agent gave
its reason with `--why` (`[pins].snapshot_require_reason`). With no computable diff, a large one,
one outside the item's globs, or `--approval request`, a person is asked as before. The answer is
recorded as `policy:pins_snapshot` and quotes the diffstat, so it shows as informational in
`approvals log`.

So that a re-record cannot hide a regression, `ddflow review` adds the pin files' changes (the
diffstat and the first changed lines, bounded by `[pins].evidence_lines` and `evidence_files`) to
the context of every reviewer, though the generated text itself stays out of the diff. Switch it
off with `[review].pin_evidence = false`.
