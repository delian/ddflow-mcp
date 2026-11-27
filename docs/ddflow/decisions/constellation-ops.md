# Multi-repo coordination: a thin P-constellation-ops phase, proposals-only cross-repo writes, the tests repository as the default integrator (policy-overridable), stop-the-line on partial failure

Decision document for the task `MR-decide`. It restates the decision record below; the record in the event log is the source of truth (`ddflow decision show D-multirepo-answers`).

## D-multirepo-answers: Multi-repo coordination: a thin P-constellation-ops phase, proposals-only cross-repo writes, the tests repository as the default integrator (policy-overridable), stop-the-line on partial failure

status **accepted** · decided by unrecorded · recorded by Monster3-ddflow-7267fe

**Context.** R-multirepo (design theoretical; sources: Zuul Depends-On and speculative gating, west manifest freeze, Pact can-i-deploy, buf breaking, oasdiff, Sourcegraph Batch Changes, Argo app-of-apps). Existing: ddflow external sync (item state only), CN-* all open.

**Decision.** OPERATOR 2026-11-03, after R-multirepo: (1) NEW THIN PHASE P-constellation-ops (MR-, 24 tasks) extending P-constellation and P-app-infra; read-only subset first (manifest with relations, sibling reader, impact report, drift report) built on the shipped ddflow external sync, not waiting for CN-mirror or CN-sync. (2) CROSS-REPO WRITES are PROPOSALS ONLY: a forge PR or issue under the person's login, or the target's own ddflow; a direct local worktree write into a sibling is OFF unless granted per target (expiring, operator-only grant); dry-run by default; caps on repos per change set. (3) The JOINT GATE of a cross-repo change set runs in the TESTS repository as integrator BY DEFAULT, UNLESS the user or company policy defines otherwise: [constellation].integrator (repo name | tests | owner | dedicated:NAME) is a knob, org-lockable. (4) PARTIAL FAILURE: stop the line, mark the set partial, offer forward-fix, revert items (new reviewed items in reverse order) or hold; NEVER auto-revert; resume is idempotent. (5) Defaults applied for unasked points: impact and drift findings warn (D-constellation), the joint gate blocks landing only for members of a declared change set; policy sharing goes through the org layer only (no new constellation layer, D-config-layer-order stays); [schedule] repos migrates into the manifest with an alias; reads are local sibling paths first, mirror and forge reads later; the shared target-project mechanism is TM-target (no XP-target-project).

**Alternatives rejected.** Append to P-constellation; direct local writes by default; dedicated integration repo; auto-revert

Governs: `ddflow/services/constellation/**`, `ddflow/config_sections/constellation.py`, `.ddflow/constellation.toml`
