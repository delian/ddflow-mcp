# Lane chains

Task `AD-lane-chain-model` (phase `P-autodrive`). The operator's rule: items that depend on each
other, or that write the same files, run one after another in the SAME lane; everything else runs in
parallel lanes. `co_location_hints` could not say that (it clusters only the READY items, so a
dependent that is not ready yet is invisible, and over a real queue it returned one component of 110
items: a hint, not a lane). `chains` is the offline sequence a lane can follow. It only advises:
nothing is started, claimed or written.

## Where it shows

- `ddflow next --json` and `ddflow dispatch --json`: the `chains` object. Over MCP the same
  `dispatch` answer comes from `ddflow_view` with `action` = `dispatch`; no tool was added.
- `ddflow dispatch` text prints one `chain cN: a > b > c (after cM)` line per chain of more than one item.
- Code: `ddflow.core.schedule.chains(state, cfg, scope, budget, ready)`, pure and deterministic, in
  `ddflow/core/schedule/_pipeline.py`; `chain_scope(state, cfg, seeds)` names the seeds and what waits
  behind them.

## The model

1. **Items.** Open work items (tasks, docs, research, jobs) that are not removed. Running, reviewed,
   blocked and finished items are not chained: they are in another lane's hands or behind us.
2. **Edges.** `needs` (a phase or umbrella dependency stands for the open tasks below it, and a
   phase's own dependencies are inherited by its tasks) and DIRECT glob overlap between two items,
   minus `[lease] shared_globs` and `[lanes].chain_exclude_globs`. A dependency that is open but not
   in the chains (running, out of scope, unknown, in another repository) is not an edge but a wait:
   it is listed under the chain's `waits_on`. Items on a dependency cycle are left out and listed in
   `cycles`.
3. **Order.** Dependency depth, the item's wave (0 with nothing open to wait on; computed from `needs` alone, so a stale `wave:N` tag cannot mislead), then bug
   fixes first, then priority, then id. Every edge points forward in that order, so an overlap edge
   can never close a cycle.
4. **Chains are paths.** Walking that order, an item extends a chain whose last item is one of its
   predecessors (a `needs` one first, then the latest), so every step has a direct reason. With none
   to extend it starts a chain of its own: independent dependents of one item run in parallel lanes
   after it. A chain is cut at `[lanes].chain_max_items` (6) and, once `[lanes].chain_max_est_tokens`
   is set, at that many estimated tokens. With a token budget set, an item no estimate covers counts
   as the whole budget and stands alone: unknown is not unlimited. An item over the budget on its own
   is a chain of one, never dropped.
5. **After edges.** Every edge between two chains makes the later one carry `after` (direct ones
   only: an earlier chain already reached through another is not named again). Two chains whose items
   overlap are therefore always ordered, so two lanes never hold the same file at once by
   construction (a file inside `[lease] shared_globs` or `[lanes].chain_exclude_globs` is the
   exception: it makes no edge, by the operator's choice). An extension that would make two chains
   wait for each other is refused, so the chain graph is acyclic. `after` is chain-level and
   conservative: the later chain waits for the whole earlier one.

Each chain is `{id, items, links, after, waits_on, startable, est_tokens}`; a link is
`{item, after, reasons}`: the step's predecessor and the edge that ties them, `needs:X` and/or
`globs:a<>b`. `startable` is true when the head
is in the ready set and nothing comes before the chain. The whole answer is returned for the ready set
and what waits behind it (the open items that need those, transitively), not for the whole open queue:
over thousands of open items hub globs join nearly all of them into one component. The list holds the
first `[lanes].chain_max_rows` chains (20; 0 for all) and `chains_total` counts every one; chains are
numbered so that `after` only ever names a lower number, so a cut list is still consistent. Cost: the
surfaces chain the ready set and what waits behind it (about 0.3 s for 600 items on this repository's
queue); `chains()` over the whole open queue is possible but slower, since every pair of overlapping
globs is compared.

## The four ways to configure it

| Knob | Default | Meaning |
|------|---------|---------|
| `[lanes].chain_max_items` | 6 | items per chain (operator answer, D-autodrive-answers) |
| `[lanes].chain_max_est_tokens` | 0 (unset) | the lane's token budget; unset until estimates exist (AD-refill-budget) |
| `[lanes].chain_exclude_globs` | `[]` | globs that never join two items |
| `[lanes].chain_max_rows` | 20 | chains returned, earliest first |

- **File:** `.ddflow/config.toml` (or the local, company or user layer): `[lanes]` and the key.
- **CLI:** `ddflow config lanes.chain_max_items 4` (`--local` for this machine only).
- **MCP:** `ddflow_configure` with `set` = `lanes.chain_max_items` and `value`; read the result with
  `ddflow_view` and `action` = `dispatch`. No new tool is listed.
- **Prompt:** "cut the lane chains at 4 items", "stop docs/** from chaining items into one lane",
  "show me the lane chains" (the help topic `ddflow help lanes` carries the examples).

## What it does not do

It does not start a lane, assign an item to a lane or record a lane assignment: the ledger is
`AD-lane-chain-ledger`, the successor naming `AD-chain-continue`, the per-lane token estimate
`AD-refill-budget`. It does not replace `co_location_hints`, which stays as the ready-only hint.

## Record an assignment

A controller can record the ordered work for a lane after deciding which lane will perform it.
Use either CLI route with the same lane and item order.

```text
ddflow lanes assign delivery --items T1,T2 --handle native-id
ddflow session assign delivery --items T1,T2 --handle native-id
```

Over MCP, call `ddflow_session` with `action="assign"`, `lane="delivery"`,
`text="T1,T2"`, and optionally `handle="native-id"`. Use a handle from the harness
that launched the lane. The committed log applies its redaction rules before the handle can
appear in `ddflow lanes --json`.

The lane row carries `controller`, `handle`, `chain`, a zero-based `cursor`, and
`next_item`. Local and pull request completion move the cursor and record `lane.chain.advanced` or
`lane.chain.ended` in the same write. Once all items are complete, the cursor equals the
chain length and `next_item` is empty. If the next item is removed or abandoned, the
assignment ends with the cursor unchanged and no successor. This includes batch changes,
renames, and automatic removal of a settled follow-up. Reopening an earlier item returns
an active chain's cursor to that item. An ended assignment retains its historical cursor,
and the controller can assign a new chain. Repeating the same active assignment is
idempotent, including when the log masks its handle.
The assignment limit is `lanes.chain_max_items`. The ordinary lease and dependency checks
continue to govern each claim.

`lanes.chain_ledger` defaults to true. Set `chain_ledger = false` under `[lanes]` in the
project config, run `ddflow config lanes.chain_ledger false`, or call `ddflow_configure`
with `set="lanes.chain_ledger"` and `value="false"`. You can also ask the control session to
turn off the lane chain ledger. Disabling the ledger hides the assignment fields and pauses
writing assignment and cursor records. Existing records remain in the event history.
