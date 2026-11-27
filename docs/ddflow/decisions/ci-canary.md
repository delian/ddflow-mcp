# ci canary: needs wait on landed (verified is shown), canary runs on every newest main head with no daily cap, LLM triage allowed from the start, no auto-revert implied

Decision document for the task `CL-decide-latency`. It restates the decision record below; the record in the event log is the source of truth (`ddflow decision show D-ci-canary-answers-2026-11-22`).

## D-ci-canary-answers-2026-11-22: ci canary: needs wait on landed (verified is shown), canary runs on every newest main head with no daily cap, LLM triage allowed from the start, no auto-revert implied

status **accepted** · decided by operator · recorded by Monster3-ddflow-7267fe

**Context.** Research 2026-11-22 (.ddflow/local/research-ci-lane/). The operator chose the most continuous cadence and an earlier LLM step than the research recommended; both are valid and measured by CL-baseline-metrics.

**Decision.** Operator 2026-11-22 (verbatim answers to the CL-decide-latency questions): (1) 'Landed, show verified (Recommended)': needs of dependents stay on done/landed as today; status and doctor show verified/unverified and how long an item has been unverified. (2) 'Every newest main head, no cap': the canary runs the whole suite on every newest main head, coalescing to the newest sha when a run is in flight (never skipping the newest), with no per-day cap (canary_max_per_day = 0 means unlimited) and no idle threshold by default; it replaces [ci].on_merge=full for ddflow's own project. (3) 'Allow LLM triage now': CL-llm-triage is no longer optional; an LLM reads the failure packet and the referenced records for failures the packet cannot attribute, from the first version of the canary; it still files a note on the bug and never reverts. Not asked and therefore unchanged: no auto-revert in the first version (a revert may only be a proposal, operator-applied: GM-culprit-revert). Accepts D-ci-canary-worker-2026-11-22 with these answers.

**Consequences.** A continuous canary occupies the one suite slot (max_concurrent_suites=1) almost always at 2.4 merges per hour and 47-90 minute runs, so item-lane ci and integrator runs must outrank it (class order) with an age cap so the canary is not starved forever, and its result lags merges by up to one run. Host load rises; if lane ci waits grow measurably (CL-baseline-metrics lock wait) the operator may set an idle threshold or cap later by config. LLM triage costs tokens per red run: cap it (per-run token budget, max runs per day) and measure its added attribution value against the deterministic packet.

**Alternatives rejected.** Verified-gated needs (adds latency to every dependent); idle-triggered cap of 6 a day; nightly only; packet-only without LLM. Declined by the operator.

Governs: `ddflow/services/mainwatch.py`, `ddflow/services/ci/failure_packet.py`, `ddflow/templates/prompts/ci_triage.md`, `ddflow/config_sections/ci.py`

## Later answer: auto-revert (2026-11-24)

D-profiles-store-sandbox-canary-answers-2026-11-24, point (4), supersedes the no-auto-revert default above: for a consistent failure with ONE high-confidence bisected culprit, ddflow may revert the merge itself and file the bug (safeguards in that record's consequences; the default stays hold until GM-culprit-revert merges and a person flips the knob).

## Open point

Whether ddflow's own project also sets [ci].on_merge=full was asked again on 2026-11-24 and not answered. Answer (2) above states the canary replaces on_merge=full for this project; until the operator says otherwise, on_merge stays at its default.
