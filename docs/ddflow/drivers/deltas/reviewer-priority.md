# Reviewer priority and failover (DX-reviewer-failover)

A gate's reviewers can be an ORDERED chain: the first that answers is the review.

A reviewer joins the chain when it has a `priority` field (lower first; the machine-local
`.ddflow/local/reviewers.toml` layer is the place), is named in `[review].priority_default`,
or is named in `[review].gate_order` for that gate (`critic=kimi,qwen,deepseek`; replaces the
default for that gate). A reviewer with none of these runs as before, in addition to the chain.

Unavailable means: transport error, HTTP 401/403/429/5xx, quota exhausted, "API key reported
as leaked", a missing key, a timeout. That reviewer is skipped for `[review].failover_cooldown_s`
(also remembered in `.ddflow/local/reviewer-cooldown.json`, so the next gate run skips it too),
and the next one is tried. If the whole chain failed, it is retried once after the cool-down
(`failover_retries`). A reviewer that answered REVIEWED, with findings or not, is never failed over.

This chain cool-down is the resolver's own try-the-next wait. It is separate from
`[review].degraded_cooldown_s` (bug B066719c493), which sheds a reviewer whose endpoint hit a
quota/exhaustion wall from the gate's pool at the gate call site: the resolver never reads the
degraded mark, only its own cool-down file, so the two do not fight -- one waits inside a
single selection, the other prunes the pool across runs. An operator tuning one is not tuning
the other.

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
