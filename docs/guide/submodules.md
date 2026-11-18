# Submodules

A git submodule is a repository inside the repository. ddflow does not manage one as a
project of its own; it keeps a lease from crossing into one, and a claim from handing out a
worktree whose submodules silently answer for the parent. Part of the ddflow
[README](../../README.md). Decision: D-constellation (cross-boundary leases are refused;
paired items are the fix).

## Why

A fresh `git worktree add` leaves each submodule as an EMPTY directory. Git run inside it
walks up to the parent repository and answers for that: `git status` is clean, a commit
lands in the parent, and nothing says the submodule was never there. A lease whose globs
reach into a submodule has the same flaw from the other side: the parent tracks only the
submodule's commit, so the commit hook and the gates never see a change inside it.

## What a claim checks

```console
$ ddflow claim T1                       # T1 globs vendor/** ; vendor/lib is a submodule
refusing to claim T1: its lease would cross a submodule boundary.
  - 'vendor/**' can name files inside the submodule vendor/lib, a separate repository, ...
Narrow it to one side: `ddflow claim T1 --globs <the files on one side>`.
Or split it into paired items, one per repository: `ddflow split T1 --into T1-outer --into T1-inner`, ...
```

- **The lease** (`[submodules].cross_lease`): a glob that can match files inside a submodule
  AND outside it (`**`, `vendor/**` over `vendor/lib`), or a lease naming files on both sides,
  is refused. A lease wholly inside ONE submodule crosses nothing; it is noted (the work is
  committed in the submodule, then its new commit in the parent).
- **The tree** (`[submodules].verify_tree`): after the worktree is bound, each submodule must
  be initialised: not an empty directory, not a `.git` pointer that is missing, dangling or
  answers for the parent repository, and every gitlink must be declared in `.gitmodules`. With
  `refuse`, a failing claim is undone (the tree is kept) and names the exact call:
  `git -C <tree> submodule update --init --recursive`, then `ddflow claim T1` again. With
  `warn` the claim stands and each finding is printed as a warning.
- **Could not tell**: when git cannot list the submodules at all (an unreadable `.gitmodules`),
  `refuse` refuses and says so, `warn` warns; it is never read as "no submodules".

A person's `--force`, and a holder re-claiming its own live lease, skip the lease check; the
tree check is never skipped by `--force` (a force cannot vouch for the tree).

Both knobs take `refuse` (default), `warn` (claim, and print each finding as a `warning:`
line) or `off`. They are operator-only, like the other knobs that weaken a safety check:
setting one is refused for an agent and in the committed config, and goes in the local layer
(`--local`) or the environment.

```console
$ ddflow config submodules.cross_lease warn --local
$ ddflow config submodules.verify_tree off --local
```

## Looking without claiming

`ddflow submodules [--item ID]` lists the submodules (`.gitmodules` entries and index
gitlinks), which are unusable in the tree (the item's own worktree with `--item`, else this
one) and which of the item's globs cross one. Over MCP it is the `submodules` action of
`ddflow_view`: `ddflow_view action=submodules item=T1`. Exit 2 when git could not list the
submodules, never "none".

A prompt that uses it: *"Before you take CN-7, check whether its files cross a submodule
(`ddflow submodules --item CN-7`); if they do, split it into paired items instead of
claiming it."*

A lease on the submodule's own path (`vendor/lib`) is read as inside it: the parent tracks
that path as one gitlink, and bumping the pointer is the parent's change, made after the work
inside the submodule is committed.

## Not covered

The commit a submodule is checked out at is not compared with the gitlink: a submodule at
another commit is initialised and usable, and updating it is the item's own work.
