# Hermes as a worker lane first, no install without separate consent; memory write ladder: lessons auto-accepted, decisions proposed

Decision document for the task `HR-decide`. It restates the decision record below; the record in the event log is the source of truth (`ddflow decision show D-hermes-and-memory-answers-2026-11-24`).

## D-hermes-and-memory-answers-2026-11-24: Hermes as a worker lane first, no install without separate consent; memory write ladder: lessons auto-accepted, decisions proposed

status **accepted** · decided by coordinator · recorded by Monster3-ddflow-7267fe

**Context.** Open decisions HR-decide and MEM-write-ladder after the Hermes and memory research (.ddflow/local/research-hermes, research-agent-memory).

**Decision.** Operator answers 2026-11-24 (AskUserQuestion): (1) Hermes Agent is driven as a WORKER LANE first (HR-descriptor, HR-lane-mcp-inject, HR-lane-driver); the control-agent recipe stays queued; installing a probe copy needs a separate consent; (2) memory write ladder defaults: agent-written lessons and memories are accepted immediately but flagged agent-written; agent-written decisions and rules are proposed and wait for a person; operator-written records are accepted at once; per-agent private scope off by default. Recorded by the coordinator quoting the answers (trust: coordinator, not signed).

**Consequences.** HR-descriptor/HR-lane-mcp-inject/HR-lane-driver may start; HR-probes waits; MEM-write-ladder implements the defaults.

Governs: `ddflow/harnesses/hermes.toml`, `ddflow/services/memory*.py`, `ddflow/services/lanes/prepare.py`

Still open from HR-decide (not answered on 2026-11-24): the lane memory and skill-write policy and the sandbox port, which are HR-sandbox-port's DECIDE. HR-probes needs the operator's separate consent to install a probe copy.
