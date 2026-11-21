# Token and prompt-cache hygiene

Token spend in a session is dominated by the input context that grows every turn, not by the
outputs the answer emits. The cheapest token is the one the model does not re-read, and the
cheapest re-read is the one the server serves from a prompt cache instead of computing. This
page is the short list of habits that keep a session's cache warm and its context from growing
for no reason.

    ddflow metrics summary    where the spend actually went (cache hits and misses apart)

## Keep the input stable

* Do not change the model or the reasoning effort mid-session, and do not change an MCP tool set
  that is sent eagerly (not deferred). Each one invalidates the cached prefix, so a "cheap"
  switch re-pays for every token that preceded it. A change to a deferred tool set is the
  exception (see below).
* Keep MCP tools deferred (tool search). Deferred tools are discovered on demand, so the long
  tool list is not re-sent and re-cached each call.
* `list_changed` with deferred tools does not bust the cache: the tool list is not part of the
  cached prefix, so a new tool appears without invalidating it. This matters for P-soft-upgrade,
  which adds a tool and must not cost the whole session its cache.
* The text ddflow hands a client at connect (the MCP instructions and tool descriptions) stays
  byte-stable: no timestamps, counters or per-session state in it. It sits at the front of the
  cached prefix, so one changed byte there re-pays for everything after it. Volatile facts
  belong in the brief, which is read per turn (decision D-prompt-layers-r2). A doctor lint for
  this is planned under CC-cache-policy; until it lands, keep that text stable by hand.

## Set idleCompaction on

`idleCompaction` compacts the context while the session is idle, so a long wait does not turn
into a long re-read when work resumes. It is the difference between paying for a context that
grew while nothing happened and resuming from a compacted one.

## Read the cache line, not just the total

The status line's `Prompt cache (main)` `/usage` line separates cache hits from the tokens the
model actually computed. A change that looks like spend may be a nearly-free re-read, and a
change that looks free may be a real re-read. Judge the cache line, not only the `main` total.

The one number that does not matter is a token count alone: the same count on a warm cache and
a cold cache mean different money.
