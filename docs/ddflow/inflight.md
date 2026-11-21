# Runs in flight: identical requests share one suite run

A `ci` or `unit_tests` command gate asks the result cache (`[resultcache]`) first. When the cache
has nothing, and another gate run with the SAME key is already running, the request waits for it
and takes its result instead of starting a duplicate suite (SEG-inflight-registry).

* **Key.** The `[resultcache]` key: the code tree (a dirty tree by its content), the gate, the
  command, the Python version, the dependency lock files and `[resultcache].env_vars`. A request
  shares only when the key is identical; a different tree, command or environment never shares, and
  a registry belongs to one project.
* **Registry.** `.ddflow/local/inflight/` of the primary checkout (worktrees of one project share
  it), three files per key: `<key>.lock` (held with an flock by the process that runs it),
  `<key>.json` (who, pid, token) and `<key>.result.json` (the owner's outcome and evidence, tied to
  the owner's token, written before the lock is given back).
* **A dead owner never blocks.** The lock is the kernel's: a killed owner frees it. A waiter that
  finds no result with the owner's token runs the gate itself. A result of an earlier run is never
  shared; an old entry whose owner is gone is removed after `[inflight].stale_s`.
* **A failure is not hidden.** `passed` and `failed` are shared; every waiter is told what the
  owner got, with the owner's evidence, `shared: true`, `shared_with` and its own wait in
  `waited_s` (however `[resultcache].reuse_failed` is set). `unavailable` and `partial` are not
  shared: a waiter then runs.
* **Bounded.** A request waits at most `[inflight].wait_s` (default 3600), looking every
  `[inflight].poll_s` and keeping its lease alive; past that the gate is recorded `unavailable`
  naming the holder, never `passed`.
* **Off.** `[inflight].enabled = false` runs every request. Knobs: `ddflow config --explain
  inflight`, `ddflow config --set inflight.wait_s 600`.
