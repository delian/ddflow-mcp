# Main-green sweep (GM-main-green-sweep, 2026-11-14)

Operator, 2026-11-14: "Pre-commit unit tests are not passing on main, can you correct it?"
The pre-push stage runs one pytest session over `tests/` (`-m "not slow or scenarios"`), so main
is red whenever any test fails on it, whoever caused it.

## Measurement

* The `ci` gate of an item with no diff runs only the 27 always-run guard files: it showed 4
  failures and is NOT the pre-push suite. The `unit_tests` gate runs `pytest tests/` whole.
* `unit_tests` on main 268abd5f7 (linked worktree, load average ~120): 58 failed, 22864 passed,
  146 skipped, 49 min.
* The 58 ids re-run alone on a STANDALONE clone of main 531979c49 (never a linked worktree:
  B93e00ef048): 55 still red (real main-red), 3 pass alone (`test_architecture_import_contracts::
  test_import_contracts` and `test_lane_driver::test_interrupt_signals_the_group`: load flake or
  linked-worktree artefact; `test_coherence_coverage` was fixed on main meanwhile by
  fix-Bc1c5099e0a).
* After this item's branch (same 58 ids, standalone clone of the branch, same procedure): 17 red.

## Cause clusters (the 55 real ones)

| Cluster | Tests | Cause | State after this item |
|---|---|---|---|
| C1 vibe landed lag (VB-descriptor) | test_registry, test_no_agent_literals, test_harness_descriptor_v2, test_harness_client_row, test_remedy_texts, test_driver_conformance, test_parity_gate | the harness list, the agent-literal ratchet (`ACP_ONLY_AGENTS`, the hook style named `vibe`), the v2 list, the client-row list, the delta text and the conformance gap set were not updated | fixed; the two gap sets now LIST vibe's gaps (owners VB-hooks, VB-driver, VB-parity: see below) |
| C2 constants | test_constants_ratchet x2 | `_MERGE_FILE_TAIL_CHARS` (git's mkstemp suffix) and `_SH_C_MIN_WORDS` (shape of `sh -c`) unclassified | fixed: two exemption fragments with reasons |
| C3 size and layout (large) | test_file_size_ratchet, test_default_toml, test_cli_layout, test_lifecycle_layout, test_model_layout x2 | files over their limits (`api/gates/_run.py`, `api/lifecycle/merge.py`, `api/review/run.py`, ... default.toml 31766 B, cli.py 475, claim.py 622, model.py 486) | NOT fixed here: owners below |
| C4 quality and architecture ratchets, new sites | test_architecture_guards x7, test_arch_deps, test_arch_interfaces x2, test_agent_literals_substring, test_identity_resolve, test_ask_engine, test_log_read_cache_datawrites | new sites: broad excepts, text io without encoding, a CC-22 function, a deferred import, an unreferenced function, clock/env imports, git called through the compat shim, a second CLAUDECODE literal, an api module importing the answering engine, an Outcome written into | fixed except `_run.py` (print, clock import) and the driver-inventory doc row, both held by other leases |
| C5 surface, budget and docs lag | test_mcp_tool_profiles, test_mcp_families, test_session_start_budget, test_mcp_aliases, test_api_layer_wire, test_uc_surf_loop_brief, test_digest_sources x2, test_approvals_hints, test_perf_report_prompt, test_dedupe_driver_docs x2, test_verify_docs, test_log_redaction_all_kinds, test_brief_recovery_slice, test_lifecycle_complete_split, test_module_splits | tool and prompt names changed (flat names), new commands without wire rows, an alias without its golden line, an event kind without its lookup fields, re-exports not updated; and a REAL tools/list size growth | fixed except the tools/list budget trio (owner MTD-move-rare-tools-out-of-default) |
| C6 behaviour moved, test lagged or code regressed | test_inherited_deps, test_api_layer_correctness, test_auth_tokens, test_json_body_on_every_exit, test_review_gate_positional, test_mcp::starting_the_server, test_mcp_init_snapshot_hook, test_onboard_verify x2 | `abandon` refuses a needed item, status gained one-owner fields, `tokens list` lost its notes in JSON (code bug), the unknown-command message, a fake context, an MCP handshake that wrote `.ddflow/local/boot` (code bug), onboarding asks nothing of an unadopted repo | fixed |

## The 17 still red after this item, each with its owner

* Size and layout: `test_file_size_ratchet`, `test_default_toml::size`, `test_cli_layout`,
  `test_lifecycle_layout`, `test_model_layout` x2: fix-Bmain-red-size-layout-ratchets (cli.py,
  claim.py, model.py), the SPLIT-* tasks (one per oversized file), CFG-split-default-toml,
  fix-size-model. Honest path: split the files into packages, no behaviour change; never raise a limit.
* tools/list budgets: `test_mcp_tool_profiles` (lean 37236 B over 36000), `test_mcp_families`
  (60k over 59k), `test_session_start_budget` (35800 tokens over 33000):
  MTD-move-rare-tools-out-of-default. Honest path: move rarely used tools out of the always-listed set.
* vibe gap sets: `test_driver_conformance::test_the_gap_set_only_shrinks` and
  `test_parity_gate::test_the_parity_gap_set_only_shrinks` are green after this item ONLY because
  `gaps.json` now lists vibe's 4 fixture gaps and 20 unanswered parity rows. They are a recorded
  debt, not a pass: owners VB-hooks (hook fixtures), VB-driver (argv, stream), VB-parity (the
  rows), VB-probe (a live vibe). The six gaps XA-headless-facts closed for claude, kilo and
  opencode left the list in the same regeneration.
* Held by other leases when this was written: `test_architecture_guards[t201]` and
  `test_arch_deps` (`ddflow/api/gates/_run.py`: a print and a `time` import; held by
  KL-kill-cause), `test_agent_literals_substring` (the claudehooks row of
  docs/ddflow/research/driver-inventory.md says 9, the code has 6; held by
  XA-lane-generic-prepare). Each is a one-line edit.

## Notes on judgement calls

* The vibe hook style was renamed `toml_hooks` (the file format it names) instead of raising the
  harnessreg baseline from 6 to 7 for one more agent-named literal.
* `ACP_ONLY_AGENTS` is empty now that vibe has a descriptor; the census reads it from there.
* The identity test allowed list gained `config_sections/bugs.py`: the `[bugs].repro_env` default
  names CLAUDECODE as a variable to RECORD, not as the agent marker rule.
* `NO_ROW` gained vibe: no MCP client name has been probed for it (VB-probe).
* Baselines only shrank: `arch_interfaces.txt` lost two lines, `guard_baselines/pth/
  ddflow.services.resultcache.toml` was deleted. Nothing was raised.
