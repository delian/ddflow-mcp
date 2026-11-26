# Architecture ops and product ops are thin integration phases: one canonical requirement kind, one trace engine, a derived architecture model as proposals, fitness warn-by-default

Decision document for the task `PO-decide`. It restates the decision record below; the record in the event log is the source of truth (`ddflow decision show D-arch-product-answers`).

## D-arch-product-answers: Architecture ops and product ops are thin integration phases: one canonical requirement kind, one trace engine, a derived architecture model as proposals, fitness warn-by-default

status **accepted** · decided by unrecorded · recorded by Monster3-ddflow-7267fe

**Context.** R-arch-product (measured: 445 decisions, 0 records of the shipped requirement/fitness/risk/stakeholder/assumption/proposal kinds, 31 percent of tasks cite a D- id, 11 percent an R- id, traceability planned seven times, 11 of 19 architecture follow-ups idle 24 days, 50 percent of decisions with empty consequences).

**Decision.** OPERATOR 2026-11-03, after R-arch-product: (1) TWO THIN INTEGRATION PHASES, P-architecture-ops (AR-) and P-product-ops (PO-; PD- is taken by product-docs), carrying needs-edges into P-decisions, P-product-docs, P-iac, P-constellation and rewriting none of them. The shared target-project mechanism is the already filed TM-target (not a separate XP-target-project); its requirements from this track are appended to it. (2) ONE CANONICAL REQUIREMENT KIND with a class (engineering, product, nfr, constraint) and a shared link vocabulary (realises, refines, verifies, governs, derived_from); PO-kinds-reconcile maps the seven overlapping kinds (shipped requirement, RQM, PD-req, SD, US, SPEC, SDD) BEFORE RQM-model, PD-req-kind and SD-model are built. (3) The ARCHITECTURE MODEL is derived: elements and edges are PROPOSALS the operator accepts, never silent writes; fitness checks WARN by default and block per fitness; a check that could not run is unavailable, never passed; checks for other stacks are proposed through the toolkit with consent, never installed. (4) ONE TRACE ENGINE: a citation index then one ddflow trace matrix; the seven per-kind trace tasks (RQM-trace, US-trace, SPEC-trace, PD-trace, SDD-trace, CN-trace, TF-trace) become adapters of it. (5) Defaults applied for unasked points: ddflow records and checks environments and never deploys (IA-release extends the environment kind), auto-promotion stays opt-in; assessments run weekly and at phase close through SCH-project-review once it is released from its hold; PM and architect agents get a docs-and-records lease profile and never edit product code.

**Alternatives rejected.** Fold into existing phases; separate requirement kinds with links; write derived model directly; separate trace engines

Governs: `ddflow/templates/kinds/**`, `ddflow/services/architecture/**`, `ddflow/services/product/**`, `docs/ARCHITECTURE.md`
