# Reviewer priority and failover (DX-reviewer-failover)

A gate's reviewers can be an ORDERED chain: the first that answers is the review.

For a gate the ORDERED CHAIN is decided once, and it is the whole try order of the chain (reviewers outside it run as before, see below):

- if `[review].gate_order` has an entry for that gate (`critic=kimi,qwen,deepseek`), that entry
  IS the chain for that gate — it replaces `[review].priority_default` for it, and ONLY the named
  reviewers run: the gate's other reviewers are stopped (a `critic=kimi` entry reviews with kimi
  alone), and their findings are not merged into the gate record;
- otherwise a reviewer joins the chain when it has a `priority` field (lower first) or, after
  those, is named in `[review].priority_default`.

For a gate WITHOUT a `gate_order` entry, a reviewer with a `priority` or named in the default list
is IN the chain; one with none of these is not part of the chain itself, so it falls to `run_chain`'s caller: an un-prioritised
reviewer still runs as before (the resolver returns it in `rest`), separate from the ordered
chain. The machine-local `.ddflow/local/reviewers.toml` layer is the place for `priority`.

Unavailable means: transport error, HTTP 401/403/429/5xx, quota exhausted, "API key reported
as leaked", a missing key, a timeout. That reviewer is skipped for `[review].failover_cooldown_s`
(also remembered in `.ddflow/local/reviewer-cooldown.json`, so the next gate run skips it too),
and the next one is tried. If the whole chain failed, it is retried after the cool-down
(`failover_retries`). A reviewer that answered REVIEWED, with findings or not, is never failed over.

The resolver's cool-down file is its OWN memory of an unavailable reviewer. It is separate from
`[review].degraded_cooldown_s` (bug B066719c493), which sheds a reviewer whose endpoint hit a
quota/exhaustion wall from the gate's pool at the gate call site: the resolver never reads the
degraded mark, the pool stage never reads the resolver's file. Each is one knob for its own
caller; an operator tuning one is not tuning the other.

Evidence (`failover` on the gate record) lists every reviewer tried, each skip's reason, the
retry, and `answered_by` / `answered_family`. Independence is judged on the recorded answerer:
if only the author's family answers, the gate stays unavailable for independence.

Reuses the shared resolver `ddflow/services/review_priority.py`; `run_chain` takes any
`call(reviewer)`, so lane model fallback reuses it.

## Example order for this project (machine-local; not committed)

Fast first, qwen next, DeepSeek last for the substantive review:

    ddflow config --local --set review.priority_default '["gemini","kimi","qwen","deepseek"]'

or, per reviewer in `.ddflow/local/reviewers.toml`: `priority = 1` (gemini), `1` (kimi),
`2` (qwen), `3` (deepseek). Equal priorities keep config order.

Every knob is also settable per run (`DDFLOW_REVIEW_PRIORITY_DEFAULT`, ...) and over MCP
(`ddflow_configure`).
