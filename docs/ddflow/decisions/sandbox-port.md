# Definitions: SKILL.md-compatible skills, agents and agent rules in separate directories, ddflow rules as records, lockfile of digests; one sandbox port; auto-revert allowed for single-culprit reds

Decision document for the task `HR-sandbox-port`. It restates the decision record below; the record in the event log is the source of truth (`ddflow decision show D-profiles-store-sandbox-canary-answers-2026-11-24`).

## D-profiles-store-sandbox-canary-answers-2026-11-24: Definitions: SKILL.md-compatible skills, agents and agent rules in separate directories, ddflow rules as records, lockfile of digests; one sandbox port; auto-revert allowed for single-culprit reds

status **accepted** · decided by coordinator · recorded by Monster3-ddflow-7267fe

**Context.** Open DECIDE tasks PRF-decide, HR-sandbox-port and CL-decide-latency; research in .ddflow/local/research-agent-profiles, research-hermes and research-ci-lane.

**Decision.** Operator answers 2026-11-24 (AskUserQuestion), verbatim where quoted: (1) PRF-decide store: 'We want to use skill.md compatible approach as much as possible and yet we want agents and skills separated in different directories and rules - the ones that belong to ddflow in records and agent rules separately in own directory to'. READING (to confirm with the operator): skills are SKILL.md-compatible folders in their own directory (.agents/skills/ per the open standard); AGENT definitions live in a SEPARATE directory (not mixed with skills); ddflow's OWN rules stay RECORDS in the event log (`ddflow rule`); rules written FOR agents (agent-facing rule files, like .claude/rules or .cursor/rules) live in their OWN directory, emitted per harness. So: three on-disk kinds (skills, agents, agent rules), SKILL.md-compatible wherever a standard exists, plus ddflow rules/decisions as records; this REJECTS 'one record for all' and 'files only'. (2) copy versus reference: a lockfile of content digests with snapshotted copies in the project, no live fetch at spawn, an update is a person-approved digest change shown as a diff. (3) HR-sandbox-port: ONE sandbox port with an in-memory fake and a docker adapter first (container and ssh families later), migrate DBG-sandbox-docker as the proof; SEC-sandbox, SJ-container-run and the ssh remote bundle re-point to it. (4) CL-decide-latency: 'Allow auto-revert for single-culprit reds': for a consistent failure with ONE high-confidence culprit (bisected), ddflow reverts the merge by itself and files the bug. The ON_MERGE=full question for ddflow's own project was NOT answered (the chosen option addressed only the revert): ask again. Recorded by the coordinator quoting the answers (trust: coordinator, not signed).

**Consequences.** PRF-* store tasks follow the three-directory design; the lockfile of digests is required before any company catalogue import; Sandbox port task replaces four container runners; GM-culprit-revert may revert by itself with safeguards (verified twice, a normal revert commit, never a history rewrite, a notify, a kill switch, a rate cap; default stays hold until it merges and a person flips the knob).

Governs: `ddflow/core/defs.py`, `ddflow/services/ci/*.py`, `ddflow/adapters/sandbox.py`, `ddflow/harnesses/*.toml`

## Scope of this document

This closes only the DECIDE half of HR-sandbox-port: point (3) of the record above answers it (ONE sandbox port, in-memory fake and docker adapter first, container and ssh families later; DBG-sandbox-docker migrates as the proof; SEC-sandbox, SJ-container-run and the ssh remote bundle re-point to it). Points (1), (2) and (4) answer other tasks (PRF-decide, CL-decide-latency). The build is HR-sandbox-port-build; named per-host profiles are VS-sandbox-profiles.
