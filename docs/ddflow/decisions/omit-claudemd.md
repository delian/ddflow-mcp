# Lean agent definitions: [agents].omit_claude_md knob, default off

Decision document for the task `LS-agents-omit-claudemd`. It restates the decision record below; the record in the event log is the source of truth (`ddflow decision show D-omit-claudemd-knob`).

## D-omit-claudemd-knob: Lean agent definitions: [agents].omit_claude_md knob, default off

status **accepted** · decided by operator · recorded by dec-recorder9

**Decision.** Operator 2026-10-24: add a knob [agents].omit_claude_md, default off; ddflow adopt writes omitClaudeMd into the generated lean role definitions only when it is on. Measured: 17.0K to 15.9K tokens per subagent at a 2.5 KB CLAUDE.md; the cost is the project's own instructions (the ddflow contract is in the agent body and ddflow_brief serves the project rules).

**Consequences.** LS-agents-omit-claudemd becomes an implementation task (knob, adopt writer, drift note in doctor, test); the knob is layered like other config.

Governs: `ddflow/templates/claude_agents/**`, `ddflow/services/leanagents.py`

The build (knob, adopt writer, doctor drift note, tests) is LS-agents-omit-claudemd-build.
