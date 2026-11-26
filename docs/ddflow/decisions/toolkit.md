# Project toolkit: answers to TK-decide

Decision document for the task `TK-decide`. It restates the decision record below; the record in the event log is the source of truth (`ddflow decision show D-toolkit-answers`).

## D-toolkit-answers: Project toolkit: answers to TK-decide

status **accepted** · decided by unrecorded · recorded by Monster3-ddflow-7267fe

**Context.** Operator answers 2026-11-01 via AskUserQuestion; recommended defaults except consent granularity (operator chose per tool first, then per bundle).

**Decision.** (1) Default-on set = pre-commit hygiene hooks, gitleaks and the stack's fast formatter/linter at commit; type checks, audits and tests at push and CI. (2) Consent: per tool the first time, then per bundle for later reviews; a declined tool is remembered. (3) Standard .pre-commit-config.yaml, prek preferred when installed; an existing lefthook, husky or pre-commit is extended, never doubled. (4) Network scanners (pip-audit, osv-scanner, trufflehog verify, link checks): consent once per kind; unavailable, never passed, when offline. (5) Every proposed tool pinned to an explicit version with a check date, never latest. (6) TK-catalog is built standalone and merged into the SC-catalogue registry when that lands: the edge TK-catalog -> SC-catalogue is dropped.

**Alternatives rejected.** Hygiene+gitleaks only; everything in the on class; consent per bundle only; per-run network consent; keep the SC-catalogue edge.

Governs: `ddflow/services/toolkit*`, `ddflow/services/precommit*`, `docs/ddflow/decisions/toolkit*`
