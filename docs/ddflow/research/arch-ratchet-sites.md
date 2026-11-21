# Architecture ratchet sites on main (fix-Bd38f875933, 2026-11-16)

Measured on a STANDALONE clone of main fb673c993 (never a linked worktree): `pytest -n 8` over
test_architecture_guards, test_layering, test_arch_deps, test_arch_interfaces,
test_file_size_ratchet, test_lifecycle_layout: 17 failed, 1455 passed. Rule applied throughout:
fix the SITE; never raise or regenerate a baseline to hide growth; a baseline file only
shrinks (deleted or lowered when the site count fell).

## Per ratchet: the sites and the slice that owns them

| Ratchet | Sites on main | Slice |
|---|---|---|
| ble001 | mcpshim/child:64, mcpshim/shim:122,153; services/swarm/lanehooks_check:110,165,252 (3 vs 2); services/wake/sinks:121; surfaces/ifacesnap:40; surfaces/mcp/_handlers:102; surfaces/tools/budget:78; surfaces/worker:58,130,149,242,270 (5 vs 4) | A (services, surfaces/mcp, budget), C (mcpshim), A2 (ifacesnap, worker: held by SU-announce) |
| s110 | surfaces/mcp/_handlers:102; surfaces/worker:58 | A, A2 |
| t201 | mcpshim/shim:378,381; services/smoke:308; services/wake/sinks:105 | A, C |
| pth | services/ci/owner_watchdog:74 (`open()` of /proc/<pid>/stat) | A |
| subprocess_calls | mcpshim/child:25; mcpshim/wire:31 | C |
| text_io_no_encoding | services/durations:67,199; services/inflight:53; services/review_priority:92; services/smoke:119,124 | A |
| deferred_imports | api/decisions:179; api/knowledge/lessons:137; api/records/_verbs:249; api/safeguards:69,70; config_sections/safeguards:13,23; core/events:96,97; services/orphan_suites:305; surfaces/declared/knowledge:56,117 | B |
| unreferenced_functions | core/events:81 discover_handlers; core/safeguards:61 trigger_event, :90 active_on; services/ci/owner_watchdog:177 pytest_unconfigure; services/wake/events:29 fire_on_event | B (owner_watchdog in A) |
| arch_deps clock-env / subprocess / shutil | api/task_jobs, mcpshim/shim+wire+child, services/ci/owner_watchdog, ci/suite_scope (shutil), eventcommit, gates/baseline_red, inflight, lanes/prepare, unpushed, surfaces/mcp_tasks | A (all but mcpshim), C |
| arch_interfaces (new call sites) | program dynamic: mcpshim/child, ci/suite_scope, smoke; program git: mcpshim/wire, branchsync (3 vs 2), eventcommit (3 vs 2); program python mcpshim/shim; protocol a2a _handlers (tasks/get, tasks/cancel: really MCP Tasks); protocol mcp mcpshim/shim, mcp_tasks; protocol jsonrpc mcpshim/wire; env gates/baseline_red, ci/owner_watchdog, mcpshim/shim | A, C |
| layering | mcpshim/shim imports `__version__`; mcpshim.shim <-> mcpshim.child module-level cycle; api.records <-> api.safeguards cycle | C; B (records/safeguards) |
| file size | services/gates/runner.py (30153 bytes over 30000) plus 14 other files over 30000 bytes | D (runner.py); the others belong to their SPLIT-* tasks |
| lifecycle layout | lifecycle.auto_sync not re-exported; api/lifecycle/claim.py 621 lines | not this bug: its own task |

## How each site was fixed in slice A (no baseline raised)

* time, os, uuid, shutil: `adapters.clock.DEFAULT` (wall, monotonic, sleep), `adapters.env`
  (`DEFAULT.get/snapshot`, `PATH_SEP`), `adapters.entropy`, `adapters.fs` (`which`, new
  `is_executable_file`), `adapters.proc` (`current_pid`, new `signal_pid`, `pid_exists`,
  `duplicate_fd`, `write_fd`), as GM-green-run-py did for `api/gates/_run.py`.
* git and process calls: `adapters.git` and `adapters.proc` directly (the retiring
  `infra.git` / `infra.proc` shims are what the census tracks).
* print: `sys.stdout.write`; text io: `encoding="utf-8"` named.
* broad `except Exception`: narrowed to the errors the body can raise.
* The MCP Tasks method names (`tasks/get|update|cancel`) were classed as A2A by the census; they
  are MCP (stable extension). They moved to `MCP_METHODS`, and the literals live once in
  `adapters/mcp.py` (the MCP home) instead of in the server.
* `owner_watchdog` is a pytest plugin: its hooks are called by name by pytest, so `__all__` names
  them (the unreferenced census reads identifiers in strings).
* Baselines lowered because their sites are gone: `text_io_no_encoding/ddflow.config_sections._layers`
  (deleted), `arch_interfaces.txt` (branchsync, eventcommit git rows).
