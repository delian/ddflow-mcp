# Mistral Vibe: tier 2, hooks project-preferred with user-level fallback, mistral family, probe install with a prompt, lane privacy off, Mistral API as a reviewer fallback

Decision document for the task `VB-decide`. It restates the decision record below; the record in the event log is the source of truth (`ddflow decision show D-vibe-answers`).

## D-vibe-answers: Mistral Vibe: tier 2, hooks project-preferred with user-level fallback, mistral family, probe install with a prompt, lane privacy off, Mistral API as a reviewer fallback

status **accepted** · decided by operator · recorded by Monster3-ddflow-7267fe

**Decision.** Operator 2026-10-31 (AskUserQuestion, VB-decide), own words: (1) tier: 'Tier 2: recorded fixtures, no live smoke (Recommended)'. (2) hook delivery: 'Both, project preferred' (write the project .vibe/hooks.toml when the folder is trusted, else fall back to user-level [REDACTED:path] with consent). (3) family: 'mistral (Recommended)'. (4) probe install: 'Yes, with a prompt each time (Recommended)'. (5) lanes: 'Yes, all three off in lanes (Recommended)' (enable_telemetry, enable_update_checks, enable_notifications false in the lane's Vibe home). (6) reviewer: 'Yes, as a fallback in the priority chain' (a Mistral reviewer entry, machine-local, used after the others once DX-reviewer-failover lands; never as the only independent reviewer by default).

Governs: `ddflow/harnesses/vibe.toml`, `ddflow/models/mistral.toml`
