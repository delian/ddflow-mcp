# Recover noise: the harness's own trees, stale entries and the counts (RC-recover-cleanup)

`ddflow recover`, `ddflow status` and `ddflow cleanup` carried leftovers nobody could act on. Four
changes, each small and tested (`tests/test_recover_noise.py`, `tests/test_cleanup_removed_items.py`).

## The harness's own trees are one line

A worktree the agent harness made (for example `.claude/worktrees/bridge-cse_*`, `.kilo/worktrees/*`)
and ddflow only adopted is the harness's to keep. When it is clean and fully merged, `recover` and
`status` no longer list one entry per item on it: they count them once, `N harness worktree(s), not
ddflow's: left to the harness`, and never touch them. An adopted tree that holds uncommitted work or
could not be measured is still listed (it may hold work nobody else has). `doctor` already folded the
same entries into one note and now uses the same predicate (`views/markdown/report.harness_quiet`).

## The counts agree

`status` said 12 recoverable situations while `recover` said 19. Both now count the same rows: every
entry except the harness's clean trees, named by what each counts ("N recoverable situation(s); M may
contain work", then the harness line). `recover --json` carries `count`, `salvageable` and `harness`.

## Stale entries are released

An open item with a recorded worktree but no lease whose tree is gone and whose branch holds nothing
is reported for ever with "nothing to salvage". `ddflow recover --apply` now records `worktree.removed`
for it (the one writer, `services/cleanup/dispose.record_item_removed`) and lists it under `released`.
A gone tree whose branch holds commits, an unmeasurable one, an adopted one and one with a lease are
never released.

## Cleanup does not call a removed item open (B37d52cecc7)

`ddflow cleanup` read `item.state` for a tree or branch of an item that `task.removed` took out of the
queue, so it said "item T is running". It now says `removed`.

Four ways: nothing to configure (every change is a correction of what is listed), the commands above,
the MCP tools `ddflow_recover` and `ddflow_status`, and a prompt such as "clear the stale recover
entries" (it runs `ddflow recover --apply`).
