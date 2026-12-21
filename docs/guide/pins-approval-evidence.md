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

The approval stays bound to the state of the pin files, never to this text.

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
