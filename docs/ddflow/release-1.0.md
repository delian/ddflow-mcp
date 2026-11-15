# Release 1.0

Release 1.0 is the smallest self-consistent ddflow a company runs, defined as a
**testable acceptance checklist** — not a schedule and not a feature wishlist. The eight
items below come from `D-scope-focus-2026-11` item (7); each is a falsifiable, measurable
predicate with the probe that verifies it. **1.0 includes the company admin persona** (item 4),
so a release that ships everything else but cannot load a company bundle is not 1.0.

Falsifier (the one negative test for this definition): an item of the checklist is not
testable — it has no number, no probe, or a probe that cannot be run. `tests/test_release_checklist.py`
enforces that each row has a measurable criterion, every named repo artifact exists, and the
checklist (not the prose) names each decision item.

Items 1–3 are **measured on one host** ("wall clock"); items 4–8 are **structural** and are
proven by the named tests/decisions. A measured item with fewer than its minimum sample is
`unavailable`, never `passed`; a structural item is `unavailable`, never `passed`, when its
probe cannot run (r-agent-parity, r-evidence-over-assertion). A `Verified by` cell names an
executable probe (a test/script that runs) or, for the parts of item 4 that ship in 1.0, the
decision that is their spec — the criterion is unsatisfied until that mechanism ships with its
own passing test.

## Checklist

| # | Acceptance criterion | Verified by |
| --- | --- | --- |
| 1 | **Install + first task under 30 min** on a clean checkout: install and one end-to-end first task (claim → gates → merge → complete) finish in under 30 min wall-clock. | `ddflow/services/install_info.py` (install) and `ddflow/services/agent_smoke.py` (a real first task in a throwaway project), gated by `tests/test_onboard_test_gate.py`; the install + first-task wall clock is timed by `ddflow perf run`. |
| 2 | **Median gate time ≤ 20 min and forced completions < 5%** per item, over a trailing 30-day measured window with at least one gate run and one completion for the item: the item's median gate-run duration is at most 20 minutes, and for each item fewer than 5% of that item's completions skipped/forced a gate. An empty or under-sampled window is `unavailable`, never `passed`. | `ddflow/services/metrics/skips.py` (gate-skip audit) and the gate-time fold under `ddflow/services/metrics/`, rendered by `ddflow perf report`. |
| 3 | **Reads under 2 s at 1M events**: reading/folding an event log of 1M events returns in under 2 s on the release host. | `scripts/logbench.py --synth 1000000`; the fixture is pinned by `tests/test_log_scale.py` and the smaller cold/warm run by `tests/bench_log_read.py`. |
| 4 | **One layered config stack and a working company bundle** — the company admin persona is IN 1.0: one layer order (shipped < company < project < local < CLI/env < company enforced), a loadable org config source, graded policies that evaluate three-valued (`unavailable` is never a pass), and an audit export. | `ddflow/config_sections/_layers.py` with `tests/test_config_layers.py` (layer order), `docs/ddflow/decisions/org-config.md` (the loadable org config source / company bundle), `tests/test_approvals_policy_complete_unavailable.py` (`unavailable` is never a pass), `docs/ddflow/decisions/graded-policies.md` (strength / `satisfied_by` spec), `ddflow/services/export/` with `tests/test_approvals_audit.py` (audit export). |
| 5 | **Every dependency behind a port**: every external dependency (git, http, fs, proc, toml, each reviewer, each forge) is reached only through `ddflow/adapters`, one implementation per function. | `tests/test_architecture_import_contracts.py` + `tests/test_adapter_modularity.py` (import-boundary and one-impl guards). |
| 6 | **Harness contract as data, at least three harnesses really tested**: a harness is a data descriptor; at least three harnesses are exercised through the conformance suite, not just declared. | `tests/harness_conformance/` with `tests/test_harness_descriptor_v2.py` and the add-a-harness flow in `tests/test_adding_a_harness.py`. |
| 7 | **Open bugs under 20 and no crashed worktree older than 24 h**: fewer than 20 open bugs, and `ddflow recover` reports no crashed worktree older than 24 h. | `ddflow/services/recovery.py` (`ddflow recover`, age per worktree) and `ddflow bug list` (open count), surfaced by `ddflow doctor`. |
| 8 | **Remote operation documented per mode**: each remote-approval mode (terminal/ssh, signed, harness, one-time code) and its limit is written down, not implied. | `docs/ddflow/approvals.md` (each level and its limit) and `docs/ddflow/decisions/remote-approvals.md` (the levels), with the executable audit in `tests/test_approvals_audit.py`. |

## Not in 1.0

No GUI and no board (D-scope-focus-2026-11 item 8): reports, stats, status, lessons,
session records and accounting are exposed through the agent interface only.
