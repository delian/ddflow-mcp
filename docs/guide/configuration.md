# Configuration

How configuration works and the id schemes. The generated knob table lives here, under "All knobs". Part of the ddflow [README](../../README.md); the reference moved out of it by D-readme-split. Every heading here keeps the anchor it had in the README.

## Configuration

1325 knobs across 112 sections, every one documented in place and listed, with its default
and its values, in the [table below](#all-knobs):

```console
$ ddflow config --explain --filter lease
lease.ttl_s = 1800   [default]
    Seconds a lease stays valid without a heartbeat. After this it is EXPIRED and
    reclaimable. Longer = fewer false expiries when an agent is deep in a slow gate;
    shorter = faster recovery after a crash.
```

Resolution: dataclass defaults → `.ddflow/config.toml` → `DDFLOW_<SECTION>_<KNOB>` env.
An unknown knob **in a file** is never a silent drop: ddflow skips it, so a config written
by a newer ddflow does not stop an older checkout, but it warns on every command and
`ddflow doctor` reports it as a problem (a typo, or a config newer than this code — merge
main). An enumerated knob (`[enforce].stale_docs = block | warn | off`, `[flow].model`,
`[lease].reclaim_policy` and every other one whose doc lists `a | b`) is held to its
declared values (`KNOB_CHOICES` in `ddflow/config.py`): a value outside them in a file is
warned about and reported the same way, and the knob takes its **strictest** allowed value
(`KNOB_STRICTEST`), not its default, so a typo makes ddflow more careful —
`stale_docs = "blok"` acts as `block`, `[upgrade].skew = "refusee"` as `refuse`. A numeric limit can fail closed the same way: `[triggers].max_fires_per_hour = -1`
(or `"ten"`) in a file acts as `0`, and no trigger fires until it is fixed. Each
knob's doc (`ddflow config --explain`) names its fallback and why; where a knob has no
safety dimension the fallback is the value that does the most checking or changes least
(`[ci].on_merge` → `full`, `[mcp].tools` → `all`, `[export].refresh` → `off`), and the
`doctor` line names the value in effect. A fallback never makes ddflow act outside this
clone (decision D-fallback-no-remote): `[flow].integration` falls back to `merge`, not
`pr`, and `[flow].claims` to `local`, not `remote`, so a typo never pushes, opens a pull
request or writes claim refs -- that happens only when someone sets it correctly. That
rule outranks strictness: a typo in a deliberately set `pr` or `remote` loosens approval
or claim exclusivity until it is fixed, and `doctor` names it (`KNOB_OUTWARD` lists each
knob's outward values). From the environment it is refused, and so
is a typo in ddflow's own source tree, where the config and the code are one commit (a process already
running when either changed, as under a merge, warns and goes on; the next one refuses it). `ddflow config --set` refuses an unknown knob (exit 1) or an invalid
value of a known one (exit 3, naming the key) outright, before writing. A map or list knob (`list[str]`, `dict[str, str]`) given by environment as JSON
refuses a non-string element instead of casting it (`null` is not the string `"None"`).
A test asserts every knob carries documentation, so the reference cannot rot.

**Which checkout a write lands in.** The committed `.ddflow/config.toml` reaches the project
through a branch, so `ddflow config --set`, `--append-toml`, `ddflow_configure`,
`workflow pipeline|gate|drop` and `reviewers add|detect --shared` write it in
the checkout the command runs in: the primary, or the linked worktree of a claimed item, whose
own gates a pipeline is then judged by. The answer of a `config` write names the file, and in a
worktree it says that the write takes effect when that branch lands; a `workflow` write names a
worktree's file in its text answer. The machine-local `.ddflow/local/config.toml` is one per machine, read from the
primary by every worktree, and is never written in a worktree. An agent's approval
(`--approval ID`) binds the checkout it was asked for and is not spent on a write that is
refused. `ddflow hooks install|uninstall --claude` (and `--harness`) write an
agent's committed settings file in the same checkout.

**Config across versions (D-compat).** An older ddflow changes the keys it knows and keeps the
rest of the file untouched. `ddflow config --set`, `--append-toml` and `ddflow_configure`
judge the keys they WRITE strictly (an unknown one is a typo, exit 1) and everything else the
file already holds the way a load does, so a section, knob or enumerated value a newer
release wrote passes through byte-identical instead of refusing every edit. A checked list or
table whose set of members grows (`[dedupe].kinds`, `[agent].routers`,
`[enforce].trailer_waivers`) ignores a member this version does not know, applies the rest
and says so (`ddflow doctor` lists each; if nothing usable is left the value below stays);
the environment and the write paths still refuse such a member. An optional top-level
`format = N` (a positive integer; none means 1) declares the config format: a file whose
format is newer than this ddflow understands (`CONFIG_FORMAT`, now 1) is read, as far as it is
understood, but every write to it is refused (exit 3) with the way to upgrade, because an
edit could lose what the newer one wrote; the format changes only when a section's shape
does, never for an added knob. A knob declares a changed default with
`knob(default_changed_in=, default_was=)` (shown in `config --explain`; a value anyone set
is never changed by it, D-upgrade-config-changes). Where a note tells you to catch up, the
advice fits how ddflow is installed (`ddflow doctor`, the skew refusal and the startup
warning): a source checkout merges main, an index install upgrades `ddflow-mcp`
(`uv tool upgrade`, `pipx upgrade`, `pip install -U` or `uvx --refresh`), a VCS or
directory install reinstalls from its source. `ddflow doctor` also lists the fields an older
ddflow skipped in `[gate.*]`, `[[reviewer]]`, `[[companion]]` and `[[macro]]`, not only on
stderr.

**Secrets in a gate's environment (SEC-gate-env-secrets).** A gate or CI command is project code
run through a shell, and a reviewer key exported into your shell (the kimi and gemini key practice)
is in its environment; the command's output is kept in the committed log. `[gates].scrub_secret_names`
is `off | warn | on`, default `warn`: `warn` leaves the environment alone and records the NAMES (never
a value) of the secret-shaped variables in the gate's evidence (`env_secret_mode`, `env_secret_names`)
and `ddflow doctor` notes them; `on` removes them from every gate and CI child; `off` does neither.
`[gates].secret_name_patterns` says which names match (default `_API_KEY`, `_TOKEN`, `_SECRET`,
`_PASSWORD`, `_PASSWD`; a variable whose name contains one, compared case-blind), and
`[gates].keep_env` (`[ci].keep_env` for CI) preserves one a gate needs (a gate that runs `ddflow review` lists its reviewer key variable there; `[ci].keep_env` applies to a bare `ddflow ci run`, while the `ci` gate's command is built from `[gates].keep_env` and its evidence names what that command saw). Names in `keep_env` and `scrub_env` are exact (environment variables are case-sensitive; only the patterns match case-blind), and a variable a gate declares itself (`env` in its definition, or a one-off `--env`) is the project's own choice: it is neither scrubbed nor named, and the evidence names the AMBIENT variables the command inherited; the environment variable of a knob (`DDFLOW_GATES_SCRUB_SECRET_NAMES`) never matches. Four ways to set it:

**An agent's environment cannot loosen a person-only setting** (B7307befedc). `DDFLOW_<SECTION>_<KNOB>`
is read last, so it is the caller's own word. In an agent's command a value the config guard would
refuse in a file ([security](security.md)) is dropped, and one line on stderr says so; every other
variable works as before. Who is an agent: a call over MCP, a typed `--agent`, `DDFLOW_AGENT`, or a
harness marker such as `CLAUDECODE` in the environment. A person's own shell has none of these and
keeps the override. To give one agent session such a value, set it in `.ddflow/local/config.toml`.

A knob's own environment override (`DDFLOW_CI_TESTS_SCOPE=full ddflow gate run <item> ci`, the way to a
whole-suite ci gate) is read by the run it was given to and is NOT passed on to the stages of that run (the
hooks, the selected and the always tests): the project's own tests that assert a default would otherwise fail
in the gate and pass without it (Bdee1274a70). A name no knob reads is the project's own and passes;
`[ci].keep_env` hands a knob's variable on when a project's tests want to see it.

- the file: `[gates]` `scrub_secret_names = "on"` in `.ddflow/config.toml` (or `.ddflow/local/config.toml` for this machine);
- the CLI: `ddflow config --set gates.scrub_secret_names on`; per run, `DDFLOW_GATES_SCRUB_SECRET_NAMES=on`;
- MCP: `ddflow_configure` with `toml: '[gates]\nscrub_secret_names = "on"'` (an existing tool, no new one);
- a prompt: "stop gates seeing API keys" -- ask the agent to set `gates.scrub_secret_names` to `on`, and
  to list in `gates.keep_env` the one variable a gate really needs.

**The whole output of a ci run (B70792e9e7e).** A ci run prints and records only the last
`[ci].tail_chars` characters (default 4000) of its command's output, and the scratch tree it ran in
is deleted when it ends, so the step of a multi-step command that failed first used to leave no
trace. `[ci].keep_log` is `off | failed | always` (default `failed`): the COMPLETE output of the run
is written to `.ddflow/runs/<item>/ci-output-<time>-<pid>.log` (`_ci` for a run with no item;
`ci-merge-output-...` for the after-merge check, `ci-deferred-output-...` for the scheduled
whole-suite run), by the same writer as the gate run logs, so
only the newest 10 per item and kind are kept and the directory is machine-local and never
committed. The text is redacted like the other logs and bounded by `[ci].log_max_bytes` (default
5000000: a longer output keeps its first and last half with a line saying what was left out). The
path is in the failure message (`ci: full output: <path>`), in the result (`output_log`), in the
`ci.result` event of the after-merge check, in the ci gate's evidence note and in the merge
queue's line; `ddflow ci log [item]` lists the newest. The merge queue keeps its own log per entry
(`.ddflow/local/mergequeue/logs`), now redacted and bounded the same way. A gate that runs
`ddflow ci run` as its command keeps, in its own run log, only what that command printed: read the
`ci: full output:` line in it.

**The whole failure lines a gate keeps (B8d0932160e).** When pytest cuts a failing test's one-line reason
(an ellipsis inside a list repr), the gate keeps the whole message lines of its failure section as
`failed_details`, so the baseline-red check can tell an improvement from a new offender. Their caps are
`[ci]` knobs: `detail_lines` (lines per test, default 100), `detail_chars` (the longest line, 300),
`detail_tests` (tests per run, 10) and `details_max_chars` (the `ddflow-ci-details` line a `ddflow ci run`
prints, 200000); 0 keeps none. The failed ids and tails a gate lists have their own: `max_failed_tests`
(50), `max_tails` (10), `tail_lines` (12) and `line_chars` (240). A section past a detail cap is not kept at all, never half of it. Set them in
`.ddflow/config.toml` (or `.ddflow/local/config.toml` for this machine), with `ddflow config --set
ci.detail_lines 200`, or over MCP with `ddflow_configure`.

The same `[ci].tail_chars` also bounds the ordinary `tail` kept in every command gate's evidence
(Bb781ce5207), so the gate and `ci run` keep the same amount of trailing output.

- the file: `[ci]` `keep_log = "always"`, `log_max_bytes = 2000000`, `tail_chars = 8000` in `.ddflow/config.toml` (or `.ddflow/local/config.toml` for this machine);
- the CLI: `ddflow config --set ci.keep_log always`; per run, `DDFLOW_CI_KEEP_LOG=always`; read it back with `ddflow ci log <item>`;
- MCP: `ddflow_configure` with `toml: '[ci]\nkeep_log = "always"'` and `ddflow_ci` with `action: "log"` (existing tools, no new one);
- a prompt: "keep the full output of every ci run" -- ask the agent to set `ci.keep_log` to `always`;
  "show me the log of the last failed ci run of T1" -- ask it to run `ddflow ci log T1` and read the file it names.

### One whole-suite run settles the merged items its tree holds

An agent cannot type a pass of a command gate, so a whole suite run on a tree that already holds
N merged items used to settle none of them: each ran its own. `ddflow gate run <merged item>
unit_tests` now looks in the log for another item's recorded `unit_tests` run that ddflow can
VERIFY: passed, measured by `gate run` (the digest of the command it ran equals this gate's
command), the whole suite (`scope` full), exit 0, a pytest summary with passes and no failure, a
clean tree, and the item's merged commit an ancestor of that tree's commit. The item is then
recorded `passed` with scope `covered` and the run it relied on (`covered_by`, `covering_item`,
`covering_tree_sha`, `covering_output_digest`, `merged_sha`) and no suite starts. A run that
fails any check covers nothing; nobody's word is an input. `ci.covering_run_max` bounds how many
runs are examined, newest first (default 20, at most 500; 0 turns it off).

- the file: `[ci]` `covering_run_max = 20` in `.ddflow/config.toml` (or `.ddflow/local/config.toml` for this machine);
- the CLI: `ddflow config --set ci.covering_run_max 50`; per run, `DDFLOW_CI_COVERING_RUN_MAX=50`; the settling itself is `ddflow gate run <item> unit_tests`;
- MCP: `ddflow_configure` with `toml: '[ci]\ncovering_run_max = 50'` and `ddflow_gate` with `action: "run"` (existing tools, no new one);
- a prompt: "settle the merged items this suite run covers" -- ask the agent to run `ddflow gate run <item> unit_tests` for each; "stop looking for covering runs" -- ask it to set `ci.covering_run_max` to `0`.

### The README and these guides are managed documents

`README.md` and `docs/guide/*.md` are registered as evergreen document types (the contract the docs check validates, not a lock
on the file) by
`.ddflow/doctypes/readme.toml` and `guide.toml` (the glob-to-contract map of D-readme-split-r2:
README.md and each guide are `evergreen`; the five tables between `ddflow:begin README/...`
markers are generated: four stay in the README, the knob table lives in this guide). `ddflow docs check` validates them like any typed
document: the README must keep its front-door sections in order, and a guide may not skip a
heading level. What keeps the generated tables true is not this registration but the checks that
already exist: the five staleness tests (`tests/test_readme_toc.py`, `test_readme_command_table.py`,
`test_readme_agents_table.py`, `test_readme_tool_table.py`, `test_readme_knob_table.py`) fail when a
region differs from what its generator renders, the generators refuse to rewrite a region edited
by hand unless told to discard the edit, and the commit hook refuses a staged region whose body was
edited (`[enforce].generated_views`). Rewrite a region with `ddflow pins regenerate --only <recipe>`.

### The automatic recovery pass

A session start and `brief` settle what a dead process left unrecorded: a finished job not marked
ended, a gate run killed before it recorded (`unavailable`, never a pass) and a merge-queue entry
whose integrator is gone (requeued). Nothing else: no lease, worktree or branch is touched. The
pass runs in a background process, so the start does not wait for it, one at a time, and writes a
line to `.ddflow/local/recovery-trigger.log` (the last pass). It does nothing while `recover.enabled` is
false, `recover.auto` is `propose`, `.ddflow/local/recovery.stop` exists or the circuit breaker is
open. `recover.trigger_max_actions` (0 turns it off), `recover.trigger_interval_s` and
`recover.trigger_budget_s` bound it.

### A warm bytecode cache for a gate

A command gate runs with an empty, private `PYTHONPYCACHEPREFIX`, so it can never run a stale
pyc; the price is that every Python process of the command compiles every import again.
`[gate.<id>] pycache_python = ".venv/bin/python"` names the interpreter the command uses (a
path relative to where the gate runs, or a name on `PATH`). The gate then first compiles
`[gates].pycache_warm` into its private cache with hash-checked pycs. Nothing is guessed from
the command, and unset (the default) means no warm-up. Project modules are compiled, never
imported; installed modules are imported, so their top-level code runs before the command. A
command that mentions `check-hash-based-pycs` is left cold, and a warm-up that fails or times
out is recorded in the evidence and changes no outcome.

Compiled files are for one Python version only. The tests of `ddflow ci run` run in a scratch tree
whose virtualenv is often made by the run itself, so which Python they use is not known before.
Nothing is precompiled for them: their own processes fill the ci gate's private cache, whatever
Python they are, and the run record says for which versions it held files
(`conditions.pycache_files`).

A `-O` on the command line is not read. For an optimized gate set `env = { PYTHONOPTIMIZE = "1" }`
on the gate: the warm-up and the command then use the same cache files.

### All knobs

The table is generated from the knob declarations themselves (`uv run python -m
ddflow.views.knob_table docs/guide/configuration.md` rewrites it, and refuses a table edited by
hand unless given `--force`) and a test fails when it differs, so its count and defaults cannot
drift. A long default is left to `ddflow config --explain`. It lives in this guide, not the
README, so that a new knob never pushes the front door past its line limit.

<!-- ddflow:begin README/knobs sha=230ecfedf0ea -->
<details><summary>All 1325 knobs across 112 sections</summary>

| Knob | Default | Values |
|---|---|---|
| `adapters.platform` | `"auto"` | `auto` \| `posix` |
| `adapters.lane_transport` | `"local"` | `local` |
| `adapters.network_consent` | `{}` |  |
| `adapters.managed_files_backup` | `true` |  |
| `agent.id` | `""` |  |
| `agent.reviewer_family_must_differ` | `true` |  |
| `agent.reviewer_independence` | `"model"` | `family` \| `model` \| `off` |
| `agent.families` | (long: see `ddflow config --explain`) |  |
| `agent.family` | `""` |  |
| `agent.routers` | (long: see `ddflow config --explain`) |  |
| `agent.roles` | (long: see `ddflow config --explain`) |  |
| `agent.actors` | `{}` |  |
| `agent.default_role` | `"agent"` |  |
| `agent.operator_role` | `"operator"` |  |
| `agent.ask_ttl_s` | `86400` |  |
| `agent.ask_wait_s` | `90` |  |
| `agent.ask_code_length` | `8` |  |
| `agent.token_ttl_h` | `168` |  |
| `agent.token_max_ttl_h` | `720` |  |
| `agent.pair_ttl_s` | `300` |  |
| `agent.pair_code_length` | `10` |  |
| `agent.pair_max_attempts` | `5` |  |
| `agent.capability_verbs` | (long: see `ddflow config --explain`) |  |
| `agent.require_operator_token` | `false` |  |
| `agents.detect` | `true` |  |
| `agents.detect_max_rows` | `200` |  |
| `agents.detect_process_depth` | `6` |  |
| `approvals.use_ttl_s` | `3600` |  |
| `approvals.auto_request` | `true` |  |
| `approvals.reason_chars` | `300` |  |
| `approvals.min_digest_chars` | `8` |  |
| `approvals.accept_harness` | `true` |  |
| `approvals.transcript_dirs` | `[]` |  |
| `approvals.stale_after_s` | `21600` |  |
| `approvals.expiry_warn_s` | `600` |  |
| `approvals.policy` | `["skip_exhausted_rounds_triaged"]` |  |
| `approvals.policy_max_uses` | `1` |  |
| `approvals.policy_pin_recipes` | (long: see `ddflow config --explain`) |  |
| `approvals.policy_review_delta_rounds` | `1` |  |
| `approvals.policy_unavailable_runs` | `3` |  |
| `approvals.policy_unfixed_severities` | `["high", "critical"]` |  |
| `approvals.policy_test_gate` | `"unit_tests"` |  |
| `approvals.auto_approve_after_retries` | `0` |  |
| `approvals.standing_window_s` | `3600` |  |
| `approvals.standing_verbs` | (long: see `ddflow config --explain`) |  |
| `approvals.accept_chat_for_t3` | `false` |  |
| `approvals.forbid_chat_for_t3` | `false` |  |
| `approvals.require_approval` | `[]` |  |
| `autodrive.resume` | `"advise"` | `off` \| `advise` \| `auto` |
| `autodrive.lane_cap` | `5` |  |
| `autodrive.per_tick` | `2` |  |
| `autodrive.retries` | `3` |  |
| `autodrive.backoff_s` | `300` |  |
| `autodrive.window_s` | `21600` |  |
| `away.enabled` | `false` |  |
| `away.profile` | `"conservative"` | `conservative` \| `standard` |
| `away.conservative` | `["pins_regenerate", "claim_unavailable"]` |  |
| `away.standard` | (long: see `ddflow config --explain`) |  |
| `away.max_uses` | `1` |  |
| `away.timezone` | `""` |  |
| `away.start` | `""` |  |
| `away.until` | `""` |  |
| `away.days` | `[]` |  |
| `away.max_hours` | `72` |  |
| `away.repeat_max_days` | `30` |  |
| `baseline.keep` | `14` |  |
| `baseline.source` | `"recorded"` | `recorded` \| `off` |
| `baseline.measure` | `"off"` | `auto` \| `off` |
| `baseline.single_flight` | `"on"` | `on` \| `off` |
| `baseline.max_behind` | `150` |  |
| `baseline.count_patterns` | (long: see `ddflow config --explain`) |  |
| `bugs.file_task` | `true` |  |
| `bugs.phase` | `"bugs"` |  |
| `bugs.lint_checks` | (long: see `ddflow config --explain`) |  |
| `bugs.close_after_passes` | `3` |  |
| `bugs.named_scope_at` | `20` |  |
| `bugs.repro_capture` | `"full"` | `off` \| `basic` \| `full` |
| `bugs.repro_max_bytes` | `65536` |  |
| `bugs.repro_tail_bytes` | `4096` |  |
| `bugs.repro_events` | `10` |  |
| `bugs.repro_test_timeout_s` | `300` |  |
| `bugs.repro_runs` | `1` |  |
| `bugs.repro_env` | (long: see `ddflow config --explain`) |  |
| `bugs.repro_redact_extra` | `[]` |  |
| `cadence.integration_tests_every_tasks` | `5` |  |
| `cadence.architecture_review_every_phases` | `2` |  |
| `cadence.mutation_tests_every_phases` | `3` |  |
| `cadence.dedupe_sweep_every_tasks` | `4` |  |
| `cadence.lessons_pass_every_phases` | `4` |  |
| `cadence.max_missed` | `1` |  |
| `cadence.every_days` | `[]` |  |
| `cadence.recall_recheck_s` | `1800` |  |
| `cadence.recall_recheck_max` | `3` |  |
| `cadence.recall_recheck_floor` | `0.2` |  |
| `cadence.unproven_since` | `"2026-10-20"` |  |
| `cadence.unproven_window_days` | `30` |  |
| `changes.enabled` | `true` |  |
| `changes.min_interval_s` | `60` |  |
| `changes.brief_max_lines` | `5` |  |
| `changes.hook_max_tokens` | `200` |  |
| `changes.inject_binding_only` | `true` |  |
| `chore.globs` | (long: see `ddflow config --explain`) |  |
| `chore.skip_gates` | (long: see `ddflow config --explain`) |  |
| `ci.command` | `""` |  |
| `ci.base` | `""` |  |
| `ci.ruff_autofix` | `true` |  |
| `ci.pins_precheck` | `true` |  |
| `ci.timeout_s` | `3600` |  |
| `ci.keep_log` | `"failed"` | `off` \| `failed` \| `always` |
| `ci.log_max_bytes` | `5000000` |  |
| `ci.tail_chars` | `4000` |  |
| `ci.detail_lines` | `100` |  |
| `ci.detail_chars` | `300` |  |
| `ci.detail_tests` | `10` |  |
| `ci.details_max_chars` | `200000` |  |
| `ci.max_failed_tests` | `50` |  |
| `ci.max_tails` | `10` |  |
| `ci.tail_lines` | `12` |  |
| `ci.line_chars` | `240` |  |
| `ci.workers` | `"auto"` |  |
| `ci.min_workers` | `1` |  |
| `ci.suite_min_workers` | `8` |  |
| `ci.max_workers` | `48` |  |
| `ci.max_concurrent_suites` | `1` |  |
| `ci.selected_lock_tests` | `20` |  |
| `ci.selected_lock_s` | `600` |  |
| `ci.selected_lock_min_runs` | `5` |  |
| `ci.selected_lock_runs` | `50` |  |
| `ci.suite_wait_s` | `1800` |  |
| `ci.suite_queue_stale_s` | `120` |  |
| `ci.suite_queue_grace_s` | `120` |  |
| `ci.progress_s` | `30.0` |  |
| `ci.keep_env` | `[]` |  |
| `ci.on_merge` | `"fast"` | `off` \| `fast` \| `full` |
| `ci.tests_scope` | `"selected"` | `selected` \| `full` |
| `ci.wide_change_paths` | `[]` |  |
| `ci.wide_change_cut` | `0` |  |
| `ci.suite_scope` | `"auto"` | `auto` \| `off` \| `required` |
| `ci.suite_scope_gates` | `["unit_tests", "ci", "regression_check"]` |  |
| `ci.full_suite_interval_s` | `14400` |  |
| `ci.full_suite_max_wait_s` | `86400` |  |
| `ci.full_suite_backoff_s` | `0` |  |
| `ci.full_suite_probe_max` | `40` |  |
| `ci.full_suite_flaky_max` | `5` |  |
| `ci.full_suite_bug_max` | `5` |  |
| `ci.covering_run_max` | `20` |  |
| `ci.guard_budget_s` | `1200` |  |
| `ci.guard_throttled_from` | `0.005` |  |
| `ci.guard_test_max_s` | `1.0` |  |
| `ci.always_tests` | (long: see `ddflow config --explain`) |  |
| `ci.failed_before` | `20` |  |
| `ci.failed_before_new` | `5` |  |
| `ci.failed_before_keep` | `50` |  |
| `ci.preflight` | `[]` |  |
| `ci.tree_guards` | `["auto"]` |  |
| `ci.tree_guards_command` | `"auto"` |  |
| `companions.probe_cache_ttl_s` | `300` |  |
| `companions.tool_probe_timeout_s` | `20.0` |  |
| `companions.tool_run_timeout_s` | `300.0` |  |
| `constellation.manifest` | `".ddflow/constellation.toml"` |  |
| `constellation.default_name` | `"default"` |  |
| `constellation.default_trust` | `"external"` | `own` \| `org` \| `external` |
| `constellation.max_members` | `100` |  |
| `continuation.mode` | `"auto"` | `auto` \| `ask` \| `off` |
| `continuation.harness_modes` | `{}` |  |
| `continuation.user_mode` | `"inherit"` | `inherit` \| `auto` \| `ask` \| `off` |
| `continuation.max_consecutive` | `10` |  |
| `continuation.max_reoffers` | `2` |  |
| `continuation.max_waits` | `10` |  |
| `continuation.unfinished_lane` | `"off"` | `off` \| `once` |
| `continuation.loop_guard` | `"honor"` | `honor` \| `count` |
| `continuation.session_off_phrase` | `"continue off"` |  |
| `continuation.session_on_phrase` | `"continue on"` |  |
| `continuation.check_quota` | `true` |  |
| `continuation.quota_pause_at` | `0.95` |  |
| `controllers.record` | `true` |  |
| `controllers.heartbeat_s` | `900` |  |
| `controllers.lanes_kept` | `16` |  |
| `controllers.reason_chars` | `300` |  |
| `controllers.role` | `"control"` | `control` \| `user` \| `worker` |
| `controllers.user_asks_s` | `3600` |  |
| `daemon.enabled` | `false` |  |
| `daemon.restart_max` | `3` |  |
| `daemon.restart_window_s` | `60` |  |
| `dedupe.on_match` | `"ask"` | `ask` \| `warn` \| `off` |
| `dedupe.show_floor` | `0.35` |  |
| `dedupe.ask_threshold` | `0.55` |  |
| `dedupe.max_candidates` | `3` |  |
| `dedupe.min_words` | `8` |  |
| `dedupe.research_task_asks` | `false` |  |
| `dedupe.task_names_bug_related` | `true` |  |
| `dedupe.kinds` | (long: see `ddflow config --explain`) |  |
| `delta.since` | `"24h"` |  |
| `delta.sections` | `""` |  |
| `delta.rows` | `5` |  |
| `delta.coordinator_since` | `"1h"` |  |
| `delta.coordinator_lines` | `60` |  |
| `delta.data_rows` | `10` |  |
| `digest.escalate_after` | `"1h, 24h"` |  |
| `digest.escalate_after_red_main` | `"6h"` |  |
| `digest.text_chars` | `400` |  |
| `digest.spotcheck_min` | `1` |  |
| `digest.eta_window` | `"7d"` |  |
| `digest.eta_disagree` | `3.0` |  |
| `digest.watch` | `""` |  |
| `digest.phases` | `8` |  |
| `digest.next` | `3` |  |
| `digest.sections` | `"main, lanes, jobs, progress, bugs"` |  |
| `dispatch.enabled` | `true` |  |
| `dispatch.nudge` | `false` |  |
| `dispatch.nudge_cooldown_s` | `1200` |  |
| `dispatch.nudge_max_chars` | `400` |  |
| `dispatch.nudge_max_items` | `5` |  |
| `dispatch.verify_window_s` | `3600` |  |
| `dispatch.verify_scan_limit` | `32` |  |
| `dispatch.actions_max` | `8` |  |
| `dispatch.resume_per_lane_h` | `2` |  |
| `dispatch.tick_attempts` | `2` |  |
| `dispatch.derived_marker_max_bytes` | `1048576` |  |
| `dispatch.launches_per_h` | `4` |  |
| `dispatch.next_check_s` | `240` |  |
| `dispatch.send_max_chars` | `4000` |  |
| `dispatch.act` | (long: see `ddflow config --explain`) |  |
| `dispatch.mode` | `"propose"` | `propose` \| `launch` |
| `dispatch.kill_file` | `".ddflow/local/dispatch.off"` |  |
| `dispatch.backend` | `"spawn"` |  |
| `dispatch.launch_max` | `3` |  |
| `dispatch.launch_lock_wait_s` | `30` |  |
| `docs.severity` | `"warn"` | `block` \| `warn` \| `off` |
| `docs.check_links` | `"local"` | `off` \| `local` \| `network` |
| `docs.link_timeout_s` | `10` |  |
| `docs.check_paths` | `[]` |  |
| `docs.lint_command` | `""` |  |
| `docs.ignore_paths` | `[]` |  |
| `docs.ignore_names` | `[]` |  |
| `docs.extract` | `[]` |  |
| `docs.count` | `[]` |  |
| `docs.cli_command` | `[]` |  |
| `docs.view_stale_s` | `604800` |  |
| `docs.command_timeout_s` | `20` |  |
| `enforce.commit_without_lease` | `"warn"` | `block` \| `warn` \| `off` |
| `enforce.install_hooks_on_setup` | `true` |  |
| `enforce.require_item_trailer` | `false` |  |
| `enforce.item_trailer_keys` | `["Item"]` |  |
| `enforce.forbidden_trailers` | `[]` |  |
| `enforce.trailer_waivers` | `{}` |  |
| `enforce.event_secrets` | `"block"` | `block` \| `warn` \| `off` |
| `enforce.generated_views` | `"block"` | `block` \| `warn` \| `off` |
| `enforce.stale_docs` | `"warn"` | `block` \| `warn` \| `off` |
| `enforce.merge_commit_scope` | `"own"` | `own` \| `all` |
| `enforce.lapsed_lease` | `"accept"` | `accept` \| `holder` \| `refuse` |
| `enforce.environment_commits` | `"block"` | `block` \| `warn` \| `off` |
| `enforce.complexity_warn_at` | `18` |  |
| `enforce.doc_globs` | `["**/*.md", "**/*.rst", "**/*.adoc"]` |  |
| `enforce.doc_exclude` | (long: see `ddflow config --explain`) |  |
| `enforce.stale_rules` | `"block"` | `block` \| `warn` \| `off` |
| `enforce.readme_with_code` | `"warn"` | `block` \| `warn` \| `off` |
| `enforce.readme_code_globs` | `["ddflow/**"]` |  |
| `enforce.readme_files` | `["README.md"]` |  |
| `enforce.behind` | `"warn"` | `block` \| `warn` \| `off` |
| `enforce.max_behind` | `50` |  |
| `enforce.machine_local_keys` | `[]` |  |
| `eta.window_days` | `30.0` |  |
| `eta.min_samples` | `10` |  |
| `eta.coverage_bar` | `0.8` |  |
| `evaluation.max_miss_rate` | `0.0` |  |
| `evaluation.min_fixtures` | `1` |  |
| `export.documents` | `[]` |  |
| `export.redact` | `true` |  |
| `export.max_bytes` | `60000` |  |
| `export.refresh` | `"off"` | `off` \| `merge` \| `phase_close` \| `docs_gate` |
| `export.security_contact` | `""` |  |
| `export.security_response_days` | `0` |  |
| `export.tables` | `{}` |  |
| `fasttrack.tiny_cold_max_source_lines` | `10` |  |
| `flow.model` | `"trunk"` | `trunk` \| `gitflow` |
| `flow.integration` | `"merge"` | `merge` \| `pr` |
| `flow.forge` | `"auto"` | `auto` \| `github` \| `gitlab` |
| `flow.remote` | `"origin"` |  |
| `flow.claims` | `"local"` | `local` \| `remote` |
| `flow.develop_branch` | `"develop"` |  |
| `flow.production_branch` | `""` |  |
| `flow.feature_prefix` | `"feature/"` |  |
| `flow.bugfix_prefix` | `"bugfix/"` |  |
| `flow.hotfix_prefix` | `"hotfix/"` |  |
| `flow.release_prefix` | `"release/"` |  |
| `flow.bugfix_tags` | `["bug", "bugfix", "fix"]` |  |
| `flow.hotfix_tags` | `["hotfix"]` |  |
| `flow.pr_merge` | `"on_approval"` | `on_approval` \| `auto` \| `human` |
| `flow.pr_approvers` | `[]` |  |
| `flow.pr_bot_approvals` | `"never"` | `never` \| `signal` |
| `flow.pr_review_apps` | `[]` |  |
| `flow.pr_draft` | `false` |  |
| `flow.pr_labels` | `[]` |  |
| `flow.pr_reviewers` | `[]` |  |
| `flow.stack` | `true` |  |
| `flow.on_changes_requested` | `"reopen"` | `reopen` \| `block` |
| `flow.sync_on_next` | `true` |  |
| `flow.release_on_phase` | `false` |  |
| `flow.tag_prefix` | `"v"` |  |
| `flow.initial_version` | `"0.1.0"` |  |
| `flow.lines` | `{}` |  |
| `flow.current_line` | `"current"` |  |
| `flow.port_strategy` | `"forward-merge"` | `forward-merge` \| `cherry-pick` |
| `flow.environments` | `[]` |  |
| `flow.auto_promote` | `[]` |  |
| `flow.pr_body_template` | `""` |  |
| `flow.pr_body_cell_max` | `200` |  |
| `flow.version_files` | `{}` |  |
| `freshness.warn_commits` | `5` |  |
| `freshness.block_commits` | `0` |  |
| `gates.max_run_timeout_s` | `21600` |  |
| `gates.record_kill_facts` | `true` |  |
| `gates.task_pipeline` | (long: see `ddflow config --explain`) |  |
| `gates.doc_pipeline` | (long: see `ddflow config --explain`) |  |
| `gates.doc_globs` | `["docs/**", "*.md", "**/*.md"]` |  |
| `gates.phase_pipeline` | (long: see `ddflow config --explain`) |  |
| `gates.kind_pipelines` | `{}` |  |
| `gates.required` | `["implement", "unit_tests", "merge"]` |  |
| `gates.merge_blocked_by_failed` | `["ci"]` |  |
| `gates.unavailable_is_failure` | `false` |  |
| `gates.standards_needs_reviewer` | `true` |  |
| `gates.allow_skip_with_reason` | `true` |  |
| `gates.skip_followup` | `"auto"` | `auto` \| `warn` \| `off` |
| `gates.require_outcome` | `true` |  |
| `gates.enforce_order` | `"warn"` | `warn` \| `block` \| `off` |
| `gates.promotion_pipeline` | `["unit_tests", "merge"]` |  |
| `gates.rate_min_runs` | `5` |  |
| `gates.rate_max_fail` | `0.9` |  |
| `gates.evidence_required` | (long: see `ddflow config --explain`) |  |
| `gates.unit_tests_scope` | `"selected"` | `selected` \| `full` |
| `gates.unit_tests_small_lines` | `150` |  |
| `gates.unit_tests_max_files` | `100` |  |
| `gates.unit_tests_hub_importers` | `100` |  |
| `gates.unit_tests_max_hops` | `2` |  |
| `gates.unit_tests_name_max_tests` | `30` |  |
| `gates.unit_tests_reads_index` | `"on"` | `on` \| `off` |
| `gates.inert_change_tier` | `"python"` | `on` \| `docs` \| `python` \| `off` |
| `gates.inert_languages` | `[]` |  |
| `gates.inert_directives` | `[]` |  |
| `gates.inert_test_paths` | `[]` |  |
| `gates.baseline_red_auto` | `"on"` | `on` \| `off` |
| `gates.baseline_cache_ttl_s` | `86400` |  |
| `gates.baseline_red_rate_warn` | `10` |  |
| `gates.baseline_red_notify_to` | `"coordinator"` |  |
| `gates.scrub_env` | (long: see `ddflow config --explain`) |  |
| `gates.keep_env` | `[]` |  |
| `gates.pycache_warm` | `["pytest"]` |  |
| `gates.pycache_warm_timeout_s` | `180` |  |
| `gates.scrub_secret_names` | `"warn"` | `off` \| `warn` \| `on` |
| `gates.secret_name_patterns` | (long: see `ddflow config --explain`) |  |
| `gates.standards_wait_s` | `900` |  |
| `govern.quota_mark_1` | `0.4` |  |
| `govern.quota_mark_2` | `0.6` |  |
| `govern.quota_mark_3` | `0.8` |  |
| `govern.context_mark_1` | `0.6` |  |
| `govern.context_mark_2` | `0.75` |  |
| `govern.context_mark_3` | `0.85` |  |
| `govern.context_mark_4` | `0.95` |  |
| `govern.hysteresis` | `0.05` |  |
| `govern.cooldown_s` | `300` |  |
| `govern.tier_cap_1` | `"balanced"` | `fast` \| `balanced` \| `deep` |
| `govern.tier_cap_2` | `"fast"` | `fast` \| `balanced` \| `deep` |
| `govern.tier_cap_2_other` | `"balanced"` | `fast` \| `balanced` \| `deep` |
| `govern.effort_cap_1` | `"medium"` | `low` \| `medium` \| `high` |
| `govern.effort_cap_2` | `"low"` | `low` \| `medium` \| `high` |
| `govern.reviewer_floor_tier` | `"balanced"` | `fast` \| `balanced` \| `deep` |
| `govern.effort_floor` | `"low"` | `low` \| `medium` \| `high` |
| `govern.deep_floor` | `true` |  |
| `govern.load_governs` | `true` |  |
| `grants.max_count` | `3` |  |
| `grants.ttl_h` | `48` |  |
| `handoff.max_files` | `3` |  |
| `handoff.max_lines` | `60` |  |
| `handoff.max_bytes` | `65536` |  |
| `handoff.max_open_per_owner_file` | `5` |  |
| `handoff.min_interval_s` | `30` |  |
| `handoff.reject_breaker` | `3` |  |
| `handoff.ttl_s` | `86400` |  |
| `handoff.kinds` | `["fix", "gate_fix", "refactor", "doc"]` |  |
| `handoff_pack.max_rows` | `10` |  |
| `handoff_pack.note_chars` | `300` |  |
| `handoff_pack.sections` | (long: see `ddflow config --explain`) |  |
| `handoff_pack.preference_tag` | `"preference"` |  |
| `handoff_pack.record_directives` | `true` |  |
| `handoff_pack.max_directive_bytes` | `4000` |  |
| `handoff_pack.transcript_fallback` | `true` |  |
| `handoff_pack.transcript_dir` | `""` |  |
| `handoff_pack.transcript_scan_max` | `300` |  |
| `handoff_pack.transcript_first_bytes` | `65536` |  |
| `harness.suspended` | `["glm"]` |  |
| `health.mode` | `"propose"` | `off` \| `propose` \| `apply` |
| `health.stall_s` | `3600` |  |
| `health.runaway_s` | `14400` |  |
| `health.interval_s` | `900` |  |
| `health.shown` | `10` |  |
| `health.idle_s` | `900` |  |
| `health.check_budget_s` | `60` |  |
| `health.reply_s` | `600` |  |
| `health.crash_s` | `300` |  |
| `health.orphan_s` | `300` |  |
| `health.mode_idle` | `"inherit"` | `inherit` \| `off` \| `propose` \| `apply` |
| `health.mode_stalled` | `"apply"` | `inherit` \| `off` \| `propose` \| `apply` |
| `health.mode_unresponsive` | `"inherit"` | `inherit` \| `off` \| `propose` \| `apply` |
| `health.mode_locked` | `"inherit"` | `inherit` \| `off` \| `propose` \| `apply` |
| `health.mode_crashed` | `"apply"` | `inherit` \| `off` \| `propose` \| `apply` |
| `health.mode_runaway` | `"inherit"` | `inherit` \| `off` \| `propose` \| `apply` |
| `health.mode_orphan_wait` | `"inherit"` | `inherit` \| `off` \| `propose` \| `apply` |
| `health.host_checks` | `true` |  |
| `health.host_units` | `["claude-rc@*.service"]` |  |
| `hooks.forbidden_commands` | (long: see `ddflow config --explain`) |  |
| `hooks.allowed_commands` | (long: see `ddflow config --explain`) |  |
| `hooks.shell_tools` | `[]` |  |
| `hooks.fixture_max_age_months` | `6` |  |
| `hooks.fixture_max_reply_bytes` | `65536` |  |
| `hooks.plugin_timeout_s` | `60` |  |
| `hooks.refresh_on_upgrade` | `"propose"` | `off` \| `propose` \| `apply` |
| `ids.bug` | `"{prefix}{hash}"` |  |
| `ids.lesson` | `"{prefix}{hash}"` |  |
| `ids.research` | `"{prefix}{hash}"` |  |
| `ids.decision` | `"{prefix}{hash}"` |  |
| `ids.memory` | `"{prefix}{hash}"` |  |
| `ids.job` | `"{prefix}{hash}"` |  |
| `ids.session` | `"s{time}-{pid}"` |  |
| `ids.fix_task` | `"fix-{parent}"` |  |
| `ids.fix_task_followup` | `"fix-{parent}-{seq}"` |  |
| `ids.gate_skip_followup` | `"gskip-{parent}-{seq}"` |  |
| `ids.promotion` | `"promote-{env}-{seq}"` |  |
| `ids.ci_bug` | `"Bci-{slug}-{digest}"` |  |
| `ids.split_child` | `"{parent}.{seq}"` |  |
| `ids.imported_phase` | `"{user-text}"` |  |
| `ids.imported_task` | `"{phase}.{slug}"` |  |
| `importer.max_tasks` | `200` |  |
| `importer.preview_rows` | `8` |  |
| `importer.phase_slug_chars` | `32` |  |
| `importer.task_slug_chars` | `40` |  |
| `importer.todo_globs` | `[]` |  |
| `importer.lesson_globs` | `[]` |  |
| `importer.lesson_summary_globs` | `[]` |  |
| `importer.decision_globs` | `[]` |  |
| `importer.research_globs` | `[]` |  |
| `importer.journal_globs` | `[]` |  |
| `importer.memory_globs` | `[]` |  |
| `importer.archive_globs` | `[]` |  |
| `inflight.enabled` | `true` |  |
| `inflight.wait_s` | `3600` |  |
| `inflight.poll_s` | `0.5` |  |
| `inflight.stale_s` | `86400` |  |
| `intake.freeze` | `"warn"` | `warn` \| `enforce` \| `off` |
| `intake.freeze_at` | `1500` |  |
| `intake.request_pack` | `"on"` | `on` \| `off` |
| `intake.depth` | `"auto"` | `auto` \| `quick` \| `standard` |
| `intake.sections` | (long: see `ddflow config --explain`) |  |
| `intake.max_chars` | `6000` |  |
| `intake.section_rows` | `5` |  |
| `intake.feature_rows` | `60` |  |
| `intake.feature_share` | `8` |  |
| `intake.landing_items` | `200` |  |
| `intake.line_chars` | `72` |  |
| `intake.why_words` | `2` |  |
| `intake.prefix_chars` | `3` |  |
| `intake.relevance_floor` | `0.2` |  |
| `intake.neighbours` | `24` |  |
| `intake.lint_items` | `2000` |  |
| `intake.recent_days` | `30` |  |
| `intake.deep_at_tasks` | `8` |  |
| `lane_io.enabled` | `true` |  |
| `lane_io.max_bytes` | `4194304` |  |
| `lane_io.max_segments` | `4` |  |
| `lane_io.max_frame_chars` | `8192` |  |
| `lane_io.retention_days` | `30` |  |
| `lane_io.read_max_bytes` | `8388608` |  |
| `lane_io.anchor_interval_s` | `900` |  |
| `lane_io.tail` | `40` |  |
| `lane_io.max_tokens` | `1500` |  |
| `lane_owner.record_on_claim` | `true` |  |
| `lane_owner.ttl_s` | `5400` |  |
| `lane_owner.fence` | `"refuse"` | `refuse` \| `off` |
| `lane_owner.sessions_dir` | `""` |  |
| `lanes.window_s` | `86400` |  |
| `lanes.ghost_after_s` | `7200` |  |
| `lanes.stale_after_s` | `0` |  |
| `lanes.fleet_window_s` | `0` |  |
| `lanes.fleet_max_rows` | `18` |  |
| `lanes.fleet_items` | `5` |  |
| `lanes.fleet_failed_patterns` | (long: see `ddflow config --explain`) |  |
| `lanes.fleet_reason_chars` | `120` |  |
| `lanes.end_record` | `true` |  |
| `lanes.end_append_attempts` | `5` |  |
| `lanes.end_append_backoff_s` | `1` |  |
| `lanes.transient_exit_code` | `75` |  |
| `lanes.run_idle_s` | `900` |  |
| `lanes.run_start_s` | `120` |  |
| `lanes.run_start_retries` | `2` |  |
| `lanes.run_wall_s` | `0` |  |
| `lanes.job_resume_wait_s` | `3600` |  |
| `lanes.job_resume_poll_s` | `10` |  |
| `lanes.job_resume_ends` | `["unfinished", "idle_timeout"]` |  |
| `lanes.end_model_patterns` | (long: see `ddflow config --explain`) |  |
| `lanes.watch_interval_s` | `5` |  |
| `lanes.advise_max` | `10` |  |
| `lanes.idle_s` | `1800` |  |
| `lanes.coordinator_max_rows` | `15` |  |
| `lanes.brief_notes` | `3` |  |
| `lanes.brief_text_chars` | `1200` |  |
| `lanes.stop_grace_s` | `10` |  |
| `lanes.guard_grace_s` | `60` |  |
| `lanes.event_buffer` | `1000` |  |
| `lanes.scope` | `"none"` | `none` \| `systemd` |
| `lanes.job_unit` | `"auto"` | `auto` \| `off` \| `required` |
| `lanes.job_park` | `true` |  |
| `lanes.pass_env` | (long: see `ddflow config --explain`) |  |
| `lanes.gate_preflight` | `"refuse"` | `refuse` \| `warn` \| `off` |
| `lanes.share_home_vars` | `[]` |  |
| `lanes.http_url` | `""` |  |
| `lanes.http_user` | `""` |  |
| `lanes.http_password_env` | `"DDFLOW_LANE_HTTP_PASSWORD"` |  |
| `lanes.http_allow_remote` | `false` |  |
| `lanes.http_timeout_s` | `10` |  |
| `lanes.http_events_max_bytes` | `65536` |  |
| `lanes.http_max_children` | `32` |  |
| `lanes.http_routes` | `[]` |  |
| `lanes.stream_rules_dir` | `".ddflow/streams.d"` |  |
| `lanes.auth` | `{}` |  |
| `lanes.endpoint_slots` | `1` |  |
| `lanes.external_consumers` | `{}` |  |
| `lanes.show_external` | `true` |  |
| `lanes.external_runners` | `["node", "bun", "deno", "python*"]` |  |
| `lanes.external_max_rows` | `20` |  |
| `lanes.slot_wait_s` | `600` |  |
| `lanes.release_mode` | `"flag"` | `off` \| `flag` \| `auto` |
| `lanes.release_max` | `4` |  |
| `lanes.release_gates` | (long: see `ddflow config --explain`) |  |
| `lanes.release_machine_gates` | `["standards"]` |  |
| `lanes.chain_ledger` | `true` |  |
| `lanes.chain_sticky` | `true` |  |
| `lanes.chain_max_items` | `6` |  |
| `lanes.chain_max_est_tokens` | `0` |  |
| `lanes.chain_exclude_globs` | `[]` |  |
| `lanes.foreign_ids_max` | `16` |  |
| `lanes.chain_max_rows` | `20` |  |
| `lanes.park` | `true` |  |
| `lanes.auto_resume` | `"advise"` | `off` \| `advise` |
| `lanes.park_report_s` | `86400` |  |
| `lease.claim_needs_author` | `true` |  |
| `lease.ttl_s` | `1800` |  |
| `lease.heartbeat_s` | `300` |  |
| `lease.renew_long_commands` | `true` |  |
| `lease.renew_log_min_s` | `120` |  |
| `lease.renew_log_local_s` | `600` |  |
| `lease.grace_s` | `120` |  |
| `lease.acquire_timeout_s` | `30` |  |
| `lease.fold_retries` | `3` |  |
| `lease.record_lock_wait_s` | `180` |  |
| `lease.waiter_reservation_s` | `300` |  |
| `lease.wait_max_s` | `600` |  |
| `lease.wait_queue` | `false` |  |
| `lease.idle_max_s` | `900` |  |
| `lease.hold_max_s` | `3600` |  |
| `lease.release_at_merge` | `true` |  |
| `lease.pause_commit_message` | `"wip {item}"` |  |
| `lease.pause_brief_items` | `5` |  |
| `lease.pause_listed_files` | `50` |  |
| `lease.break_on_timeout` | `false` |  |
| `lease.reconcile_tests` | `"affected"` | `full` \| `affected` \| `off` |
| `lease.inbox_max_chars` | `2000` |  |
| `lease.inbox_max_pending` | `50` |  |
| `lease.inbox_max_receipts` | `1000` |  |
| `lease.inbox_ttl_s` | `86400` |  |
| `lease.inbox_retain_s` | `86400` |  |
| `lease.wait_cap_s` | `1800` |  |
| `lease.reclaim_policy` | `"report"` | `report` \| `auto` |
| `lease.resume_own` | `true` |  |
| `lease.shared_globs` | `[]` |  |
| `lease.new_file_globs` | (long: see `ddflow config --explain`) |  |
| `lease.append_only_globs` | `[]` |  |
| `lease.scan_view_trees_max` | `16` |  |
| `lease.scan_view_verdicts_max` | `0` |  |
| `lessons.search_backend` | `"fts5"` | `fts5` \| `like` |
| `lessons.max_results` | `5` |  |
| `lessons.snippet_chars` | `320` |  |
| `lessons.cadence_growth_pct` | `20.0` |  |
| `lessons.cadence_min_entries` | `25` |  |
| `lessons.auto_capture_on_bug` | `true` |  |
| `lessons.require_regression_test` | `true` |  |
| `lessons.reflect_after_items` | `3` |  |
| `lessons.test_file_globs` | (long: see `ddflow config --explain`) |  |
| `lessons.verify_output_lines` | `12` |  |
| `lessons.verify_load_ratio` | `1.0` |  |
| `locks.mode` | `"enforce"` | `enforce` \| `log` \| `off` |
| `locks.write_tools` | `[]` |  |
| `locks.acquire` | `"declared"` | `declared` \| `lazy` |
| `locks.hot_files` | `[]` |  |
| `locks.undeclared_write` | `"warn"` | `block` \| `warn` \| `off` |
| `locks.suggest_globs` | `true` |  |
| `locks.suggest_history` | `30` |  |
| `locks.suggest_min_items` | `2` |  |
| `locks.suggest_shown` | `5` |  |
| `locks.snapshot` | `true` |  |
| `locks.snapshot_max_age_s` | `1800` |  |
| `locks.probe` | `true` |  |
| `locks.probe_timeout_s` | `30` |  |
| `locks.probe_at` | `["claim", "gate", "merge"]` |  |
| `locks.probe_merge_tree_min_git` | `"2.38"` |  |
| `locks.optimistic` | `false` |  |
| `locks.review_reuse` | `"off"` | `off` \| `disjoint` |
| `log.reuse_parsed` | `true` |  |
| `log.max_cached_events` | `200000` |  |
| `log.lock_wait_notice_s` | `5` |  |
| `log.redact_builtin_shapes` | `true` |  |
| `log.commit_events` | `true` |  |
| `log.commit_events_at` | `["merge", "complete", "release", "stop"]` |  |
| `log.commit_events_message` | `"events: {reason}"` |  |
| `log.commit_events_scope` | `"own"` |  |
| `log.checkpoint_push` | `false` |  |
| `log.checkpoint_push_main` | `false` |  |
| `log.checkpoint_remote` | `"origin"` |  |
| `log.pre_push_events` | `"warn"` | `warn` \| `block` \| `off` |
| `log.snapshot` | `false` |  |
| `log.snapshot_min_events` | `5000` |  |
| `log.snapshot_max_mb` | `256` |  |
| `log.snapshot_stale_days` | `7` |  |
| `log.snapshot_touch_s` | `86400` |  |
| `log.evidence_blobs` | `false` |  |
| `log.evidence_blob_keys` | (long: see `ddflow config --explain`) |  |
| `log.evidence_blob_min_bytes` | `256` |  |
| `loops.max_claims_per_item` | `3` |  |
| `loops.max_transient_per_item` | `10` |  |
| `loops.max_gate_flaps` | `4` |  |
| `loops.max_reopens` | `2` |  |
| `loops.max_repeated_failures` | `3` |  |
| `loops.max_duplicate_items` | `2` |  |
| `loops.no_progress_window` | `60` |  |
| `loops.wait_cycle` | `true` |  |
| `loops.wait_cycle_shown` | `5` |  |
| `loops.wait_alarm_s` | `1200` |  |
| `loops.on_detect` | `"warn"` | `warn` \| `block` |
| `mcp.tools` | `"auto"` | `auto` \| `lean` \| `families` \| `hot+families` \| `core` \| `standard` \| `all` \| `full` |
| `mcp.rare_tools` | (long: see `ddflow config --explain`) |  |
| `mcp.worker_tools` | `"core"` | `core` \| `standard` \| `all` |
| `mcp.lane_tools` | `""` |  |
| `mcp.profile_lean_budget_tokens` | `16000` |  |
| `mcp.profile_mid_budget_tokens` | `32000` |  |
| `mcp.output_schemas` | `"off"` | `off` \| `on` |
| `mcp.state_cache` | `"on"` | `on` \| `off` |
| `mcp.next_hints` | `"off"` | `off` \| `on` \| `1` \| `2` \| `3` |
| `mcp.tasks` | `"off"` | `off` \| `auto` |
| `mcp.task_ttl_s` | `3600` |  |
| `mcp.task_poll_ms` | `2000` |  |
| `mcp.task_max` | `4` |  |
| `mcp.on_upgrade` | `"notify"` | `notify` \| `reexec` \| `off` |
| `mcp.stale_check_every_s` | `60.0` |  |
| `mcp.busy_after_s` | `10.0` |  |
| `mcp.progress_s` | `20.0` |  |
| `mcp.progress_queue_max` | `1` |  |
| `mcp.progress_max_message_chars` | `500` |  |
| `mcp.read_ahead_max` | `64` |  |
| `mcp.init_snapshot_max_age_s` | `300.0` |  |
| `mcp.shim_restart_max` | `3` |  |
| `mcp.shim_restart_window_s` | `60.0` |  |
| `mcp.shim_hello_timeout_s` | `30.0` |  |
| `mcp.shim_drain_timeout_s` | `30.0` |  |
| `mcp.shim_retiring_max` | `3` |  |
| `mcp.shim_retire_max_s` | `21600.0` |  |
| `mcp.shim_stale_check_every_s` | `2.0` |  |
| `mcp.shim_hard_restart` | `"off"` | `off` \| `on_upgrade` \| `auto` |
| `mcp.shim_max_line_bytes` | `16777216` |  |
| `mcp.announce_list_changed` | `true` |  |
| `mcp.tools_list_ttl_ms` | `30000` |  |
| `mcp.observe_timeout_s` | `10.0` |  |
| `mcp.observe_silent_sessions` | `2` |  |
| `mcp.observe_cache_rows` | `64` |  |
| `mcp.observe_cache_days` | `90` |  |
| `memory.max_chars` | `280` |  |
| `memory.brief_items` | `12` |  |
| `merge.require_gates` | `"warn"` | `warn` \| `refuse` |
| `merge.checks` | `["ci", "unit_tests"]` |  |
| `merge.stale_gate_evidence` | `"refuse"` | `refuse` \| `off` |
| `merge.fresh_gates` | `["ci", "unit_tests", "@reviewers"]` |  |
| `merge.pending_asks` | `"refuse"` | `refuse` \| `off` |
| `merge.stale_pins` | `"warn"` | `warn` \| `refuse` |
| `merge.unapproved_pins` | `"refuse"` | `warn` \| `refuse` |
| `merge.tree_guards` | `"warn"` | `off` \| `warn` \| `refuse` |
| `merge.fix_known_red` | `"tolerate"` | `hold` \| `tolerate` |
| `merge.red_reconfirm_tries` | `1` |  |
| `merge.when_main_red` | `"promiscuous"` | `hold` \| `warn` \| `allow` \| `promiscuous` |
| `merge_queue.max_batch` | `5` |  |
| `merge_queue.run_unit_tests` | `false` |  |
| `merge_queue.timeout_s` | `0` |  |
| `merge_queue.eta_default_s` | `900` |  |
| `merge_queue.eta_history` | `5` |  |
| `merge_queue.keep_history` | `50` |  |
| `merge_queue.auto_run` | `"on"` | `on` \| `off` |
| `merge_queue.auto_run_after_s` | `120` |  |
| `merge_queue.auto_run_max_parallel` | `1` |  |
| `metrics.estimate_model` | `{}` |  |
| `metrics.min_samples` | `10` |  |
| `metrics.top` | `5` |  |
| `metrics.runs_window_days` | `30` |  |
| `metrics.outlier_runs` | `0` |  |
| `metrics.forecast_runs` | `1000` |  |
| `metrics.forecast_seed` | `0` |  |
| `metrics.forecast_low_pct` | `50` |  |
| `metrics.forecast_high_pct` | `90` |  |
| `metrics.grid_step_s` | `3600` |  |
| `metrics.grid_max_folds` | `24` |  |
| `metrics.stage_size_small` | `50` |  |
| `metrics.stage_size_large` | `300` |  |
| `metrics.lock_probe_max` | `50` |  |
| `metrics.lock_red_main_window_s` | `86400` |  |
| `metrics.lock_falsifier_conflict_pct` | `5` |  |
| `metrics.lock_falsifier_red_main_pct` | `10` |  |
| `metrics.lock_revert_key` | `"locks.mode"` |  |
| `metrics.lock_revert_value` | `"strict"` |  |
| `metrics.contention_threshold` | `3` |  |
| `metrics.contention_backoff_min_s` | `7200` |  |
| `metrics.contention_backoff_max_s` | `604800` |  |
| `metrics.contention_phase` | `"B-hot-files"` |  |
| `naming.template` | `"{role}-{family}-{host}-{rand}"` |  |
| `naming.scope` | `"global"` | `global` \| `host` \| `family` |
| `naming.on_collision` | `"suffix"` | `suffix` \| `refuse` |
| `naming.max_length` | `48` |  |
| `naming.rand_length` | `4` |  |
| `naming.max_tries` | `32` |  |
| `naming.host_length` | `12` |  |
| `naming.host_label` | `""` |  |
| `next.shared_ok_globs` | `[]` |  |
| `next.per_lane` | `6` |  |
| `next.size_weights` | `{S = 1, M = 2, L = 3}` |  |
| `next.unsized_weight` | `2` |  |
| `notify.channel` | `"terminal"` | `terminal` \| `email` \| `n8n` \| `openclaw` \| `slack` \| `teams` \| `webhook` |
| `notify.ask_channel` | `"harness"` | `harness` \| `email` \| `n8n` \| `openclaw` \| `slack` \| `teams` \| `webhook` |
| `notify.endpoints` | `{}` |  |
| `notify.token_env` | `{}` |  |
| `notify.send_timeout_s` | `10.0` |  |
| `notify.ask_timeout_s` | `300.0` |  |
| `notify.ask_attempts` | `3` |  |
| `notify.email_host` | `""` |  |
| `notify.email_port` | `587` |  |
| `notify.email_from` | `""` |  |
| `notify.email_to` | `""` |  |
| `notify.email_user` | `""` |  |
| `notify.email_password_env` | `""` |  |
| `notify.email_tls` | `true` |  |
| `output.max_rows` | `50` |  |
| `output.max_chars` | `30000` |  |
| `output.non_ascii_weight` | `4` |  |
| `output.allow_full` | `true` |  |
| `output.status_fix_tasks_in_headline` | `false` |  |
| `output.status_completed_shown` | `12` |  |
| `output.json_envelope` | `false` |  |
| `perf_metrics.ring_max_bytes` | `2000000` |  |
| `perf_metrics.ring_max_age_s` | `604800` |  |
| `perf_metrics.aggregate_min_samples` | `3` |  |
| `perf_metrics.detect_min_samples` | `8` |  |
| `perf_metrics.detect_relative_threshold` | `0.2` |  |
| `perf_metrics.detect_absolute_floor_s` | `5.0` |  |
| `perf_metrics.detect_persistence_windows` | `2` |  |
| `perf_metrics.detect_creep_alpha` | `0.1` |  |
| `perf_metrics.detect_creep_threshold` | `0.1` |  |
| `perf_metrics.flaky_window_s` | `604800` |  |
| `perf_metrics.flaky_quarantine_after` | `3` |  |
| `perf_metrics.flaky_quarantine_expiry_s` | `2592000` |  |
| `perf_metrics.flaky_retry_cost_s` | `60.0` |  |
| `perf_metrics.budget_gate_p90_s` | `180.0` |  |
| `perf_metrics.budget_test_file_s` | `120.0` |  |
| `perf_metrics.budget_stage_lease_wait_s` | `120.0` |  |
| `perf_metrics.budget_stage_merge_wait_s` | `120.0` |  |
| `perf_metrics.budget_breach_min_samples` | `3` |  |
| `perf_metrics.budget_severity` | `"warn"` | `warn` \| `block` |
| `perf_metrics.prop_min_observations` | `3` |  |
| `perf_metrics.prop_marginal_gain` | `0.25` |  |
| `perf_metrics.prop_batch_dominance` | `2.0` |  |
| `perf_metrics.prop_retire_payback` | `2.0` |  |
| `perf_metrics.prop_split_share` | `0.5` |  |
| `perf_metrics.prop_shard_skew` | `0.9` |  |
| `perf_metrics.prop_select_miss_min` | `2` |  |
| `perf_metrics.prop_select_min_runs` | `3` |  |
| `perf_metrics.report_default_window` | `"28d"` |  |
| `perf_metrics.report_max_rows` | `20` |  |
| `perf_metrics.report_width` | `76` |  |
| `phases.needs_apply_default` | `"phase"` | `phase` \| `tasks` |
| `phases.locked_needs` | `[]` |  |
| `pins.recipes_file` | `".ddflow/pins.toml"` |  |
| `pins.timeout_s` | `900` |  |
| `pins.after_merge_timeout_s` | `120` |  |
| `pins.after_merge` | `"amend"` | `amend` \| `leave` \| `off` |
| `pins.parallel` | `4` |  |
| `pins.progress_s` | `30` |  |
| `pins.merge_check` | `"fast"` | `fast` \| `all` \| `off` |
| `pins.refresh_main_ttl_s` | `7200` |  |
| `pins.evidence_preview` | `true` |  |
| `pins.evidence_lines` | `12` |  |
| `pins.evidence_files` | `20` |  |
| `pins.derived` | `["readme-*", "default-toml"]` |  |
| `pins.behavioural` | (long: see `ddflow config --explain`) |  |
| `pins.snapshot_max_lines` | `20` |  |
| `pins.snapshot_in_globs` | `true` |  |
| `pins.snapshot_require_reason` | `true` |  |
| `pins.snapshot_extra_globs` | `[]` |  |
| `pins.baseline_globs` | `[]` |  |
| `pins.mergiraf` | `false` |  |
| `pins.mergiraf_globs` | `["*.py"]` |  |
| `pins.mergiraf_min_git` | `"2.44"` |  |
| `pins.mergiraf_keep_pct` | `10` |  |
| `plan.warn_missing_globs` | `true` |  |
| `premerge.enabled` | `true` |  |
| `premerge.stages` | `["pre-commit"]` |  |
| `premerge.budget_s` | `120` |  |
| `premerge.on_unavailable` | `"unavailable"` | `unavailable` \| `refuse` |
| `premerge.fix` | `true` |  |
| `premerge.commit_fixes` | `true` |  |
| `premerge.max_fix_rounds` | `1` |  |
| `premerge.precommit_command` | `"pre-commit"` |  |
| `premerge.skip_hooks` | `[]` |  |
| `premerge.generic_hooks` | `true` |  |
| `premerge.large_file_kb` | `500` |  |
| `premerge.test_command` | `"python -m pytest -q -x"` |  |
| `prices.limit` | `{}` |  |
| `prices.reset` | `{}` |  |
| `procs.reap` | `"request"` | `request` \| `auto` \| `off` |
| `procs.grace_s` | `5` |  |
| `procs.max_per_pass` | `20` |  |
| `procs.max_age_s` | `0` |  |
| `procs.lookalike` | `["roborev daemon"]` |  |
| `procs.containment_floor` | `0` |  |
| `prompts.review_system` | `""` |  |
| `prompts.review_user` | `""` |  |
| `prompts.review_checklist` | `""` |  |
| `prompts.gate_instruction` | `""` |  |
| `prompts.session_brief_header` | `""` |  |
| `prompts.mcp_instructions` | `""` |  |
| `prompts.agent_brief` | `""` |  |
| `prompts.agent_report` | `""` |  |
| `prompts.test_fallback` | `""` |  |
| `pty_sup.enabled` | `true` |  |
| `pty_sup.rows` | `50` |  |
| `pty_sup.cols` | `200` |  |
| `pty_sup.ring_bytes` | `262144` |  |
| `pty_sup.replay_bytes` | `16384` |  |
| `pty_sup.redraw_on_attach` | `true` |  |
| `pty_sup.max_clients` | `8` |  |
| `pty_sup.client_buffer_bytes` | `1048576` |  |
| `pty_sup.input_buffer_bytes` | `65536` |  |
| `pty_sup.max_packet_bytes` | `262144` |  |
| `pty_sup.hello_timeout_s` | `5.0` |  |
| `pty_sup.idle_flush_s` | `1.0` |  |
| `pty_sup.log_input` | `false` |  |
| `pty_sup.detach_key` | `"\u001c"` |  |
| `pty_sup.stop_grace_s` | `10.0` |  |
| `pty_sup.exit_linger_s` | `30.0` |  |
| `pty_sup.start_timeout_s` | `20.0` |  |
| `pty_sup.call_timeout_s` | `5.0` |  |
| `pty_sup.anchor_interval_s` | `900` |  |
| `quality.max_file_bytes` | `30000` |  |
| `quality.default_toml_max_bytes` | `46500` |  |
| `quota.stale_after_s` | `900` |  |
| `quota.claude_state` | `""` |  |
| `quota.claude_projects` | `""` |  |
| `quota.kilo_db` | `""` |  |
| `quota.snapshot_path` | `""` |  |
| `quota.samples_path` | `""` |  |
| `quota.samples_max_bytes` | `4194304` |  |
| `quota.sample_interval_s` | `300` |  |
| `quota.sample_tail_bytes` | `8192` |  |
| `quota.token_windows` | `["5h", "day", "week"]` |  |
| `quota.token_fields` | (long: see `ddflow config --explain`) |  |
| `quota.transcript_max_bytes` | `1073741824` |  |
| `quota.kilo_timeout_s` | `10.0` |  |
| `rag.command` | `""` |  |
| `rag.model_dir` | `""` |  |
| `rag.timeout_s` | `60` |  |
| `records.correct_digest_chars` | `12` |  |
| `records.correct_min_digest_chars` | `8` |  |
| `records.correct_digest_old` | `false` |  |
| `records.correct_digest_new` | `false` |  |
| `records.correct_reason_max_chars` | `500` |  |
| `records.correct_max_fields` | `8` |  |
| `records.correct_batch_max` | `200` |  |
| `recover.enabled` | `true` |  |
| `recover.auto` | `"safe"` | `safe` \| `propose` |
| `recover.max_attempts` | `2` |  |
| `recover.grace_s` | `3600` |  |
| `recover.breaker_failures` | `3` |  |
| `recover.breaker_window_s` | `3600` |  |
| `recover.abandon_stale_behind` | `0` |  |
| `recover.owners` | `"own"` | `own` \| `any` |
| `recover.trigger_max_actions` | `25` |  |
| `recover.trigger_interval_s` | `300` |  |
| `recover.trigger_budget_s` | `120` |  |
| `recovery.session_start` | `"propose"` | `propose` \| `auto` \| `off` |
| `recovery.max_rows` | `6` |  |
| `recovery.directive_chars` | `160` |  |
| `recovery.ask_lanes` | `3` |  |
| `recovery.window_s` | `3600` |  |
| `regen.conflict_class` | `"report"` | `regenerate` \| `report` \| `block` |
| `regen.recipe_classes` | `[]` |  |
| `regen.stale_status` | `"warn"` | `off` \| `warn` \| `classify` |
| `regen.main_red_exempt` | `false` |  |
| `regen.auto_commit` | `"off"` | `off` \| `propose` \| `commit` |
| `regen.data_only` | `"additions"` | `additions` \| `any` |
| `regen.max_regens_per_day` | `10` |  |
| `regen.max_regens_per_sha` | `1` |  |
| `regen.max_diff_lines` | `2000` |  |
| `reinstruct.enabled` | `true` |  |
| `reinstruct.every_calls` | `12` |  |
| `reinstruct.every_seconds` | `240` |  |
| `reinstruct.max_items` | `3` |  |
| `release.manifest_lint` | `"block"` | `block` \| `warn` \| `off` |
| `resources.cpu_busy_pct` | `0.0` |  |
| `resources.cpu_overloaded_pct` | `0.0` |  |
| `resources.psi_busy_pct` | `10.0` |  |
| `resources.psi_overloaded_pct` | `30.0` |  |
| `resources.mem_available_busy_pct` | `25.0` |  |
| `resources.mem_available_overloaded_pct` | `10.0` |  |
| `resources.disk_busy_pct` | `85.0` |  |
| `resources.disk_overloaded_pct` | `93.0` |  |
| `resources.inode_busy_pct` | `85.0` |  |
| `resources.inode_overloaded_pct` | `95.0` |  |
| `resources.pids_busy_pct` | `80.0` |  |
| `resources.pids_overloaded_pct` | `95.0` |  |
| `resources.fd_busy_pct` | `80.0` |  |
| `resources.fd_overloaded_pct` | `95.0` |  |
| `resources.surface_line` | `true` |  |
| `restart.window_s` | `3600` |  |
| `restart.lanes_max` | `10` |  |
| `restart.settle_lanes` | `true` |  |
| `resultcache.enabled` | `true` |  |
| `resultcache.keep_days` | `14` |  |
| `resultcache.max_mb` | `64` |  |
| `resultcache.reuse_failed` | `false` |  |
| `resultcache.probe_commands` | `["pytest --version", "uv --version"]` |  |
| `resultcache.env_vars` | `[]` |  |
| `review.max_rounds` | `2` |  |
| `review.partial_min_share` | `0.5` |  |
| `review.retry_unreviewed` | `true` |  |
| `review.settle_all_refuted` | `true` |  |
| `review.on_exceed` | `"refuse"` | `refuse` \| `warn` |
| `review.converge_floor` | `"HIGH"` | `HIGH` \| `MEDIUM` \| `LOW` |
| `review.delta_default` | `false` |  |
| `review.fix_round_free` | `true` |  |
| `review.require_new_work` | `true` |  |
| `review.combined_under_lines` | `150` |  |
| `review.risk_globs` | (long: see `ddflow config --explain`) |  |
| `review.triage_ignore_globs` | (long: see `ddflow config --explain`) |  |
| `review.doc_globs` | `["docs/**", "README*", "CHANGELOG*"]` |  |
| `review.exclude_globs` | (long: see `ddflow config --explain`) |  |
| `review.manifest_max_files` | `40` |  |
| `review.exclude_pin_files` | `true` |  |
| `review.pin_evidence` | `true` |  |
| `review.chunk_max_tokens` | `0` |  |
| `review.split_rounds` | `2` |  |
| `review.retry_min_answered` | `0.5` |  |
| `review.enough_reviews` | `1` |  |
| `review.degraded_cooldown_s` | `3600` |  |
| `review.priority_default` | `[]` |  |
| `review.gate_order` | `[]` |  |
| `review.failover_cooldown_s` | `300` |  |
| `review.failover_retries` | `1` |  |
| `roadmap.mode` | `"apply-safe"` | `apply-safe` \| `propose` \| `off` |
| `roadmap.max_mechanical` | `200` |  |
| `roadmap.review_every_days` | `7.0` |  |
| `roadmap.full_review_every_days` | `21.0` |  |
| `roadmap.mechanical_classes` | (long: see `ddflow config --explain`) |  |
| `roadmap.max_proposals` | `50` |  |
| `roadmap.max_bugs_per_run` | `50` |  |
| `roadmap.check_max_bytes` | `4000000` |  |
| `roadmap.domain_by` | `"phase"` | `phase` \| `all` |
| `roadmap.domain_tasks` | `80` |  |
| `roadmap.body_max_chars` | `4000` |  |
| `roadmap.max_findings` | `80` |  |
| `roadmap.reviews_dir` | `".ddflow/local/reviews"` |  |
| `roadmap.reviewer_launch` | `""` |  |
| `roadmap.max_reviewers` | `40` |  |
| `roadmap.reviewer_timeout_s` | `3600` |  |
| `roadmap.phase_review_every_days` | `7.0` |  |
| `roadmap.phase_review_on_start` | `true` |  |
| `roadmap.phase_review_max_due` | `10` |  |
| `roles.budget_tokens` | `600` |  |
| `roles.phase_closer_rules` | `[]` |  |
| `roles.fixer_rules` | `[]` |  |
| `roles.researcher_rules` | `[]` |  |
| `roles.reviewer_rules` | `[]` |  |
| `rules.max_rules` | `200` |  |
| `rules.max_size_bytes` | `50000` |  |
| `rules.tags_allowed` | `[]` |  |
| `rules.scopes_allowed` | `["project", "phase", "task"]` |  |
| `safeguards.default_trigger` | `"session_start"` |  |
| `safeguards.max_text_chars` | `600` |  |
| `safeguards.door_max_chars` | `2000` |  |
| `safeguards.agent_actions` | `["inject", "consult", "require_ack"]` |  |
| `schedule.parallel` | `"auto"` | `auto` \| `fixed` |
| `schedule.max_parallel_tasks` | `4` |  |
| `schedule.max_parallel_min` | `2` |  |
| `schedule.max_parallel_max` | `8` |  |
| `schedule.adapt_up_after_s` | `600` |  |
| `schedule.adapt_cooldown_s` | `300` |  |
| `schedule.signal_interval_s` | `60` |  |
| `schedule.signals` | (long: see `ddflow config --explain`) |  |
| `schedule.ready_policy` | `"deps_and_lease"` | `deps_and_lease` \| `deps_only` |
| `schedule.docs_ignore_phase_needs` | `true` |  |
| `schedule.cycle_policy` | `"error"` | `error` \| `warn` |
| `schedule.unknown_dep_policy` | `"block"` | `block` \| `warn` |
| `schedule.empty_phase` | `"note"` | `note` \| `problem` \| `off` |
| `schedule.phase_full_suite` | `"require"` | `off` \| `require` \| `run` |
| `schedule.auto_order` | `"propose"` | `off` \| `propose` \| `apply` |
| `schedule.optimizer` | `"greedy-v1"` |  |
| `schedule.order` | (long: see `ddflow config --explain`) |  |
| `schedule.order_pin` | `[]` |  |
| `schedule.bugs_first` | `true` |  |
| `schedule.reserved_slots` | `0` |  |
| `schedule.reserved_tags` | `["ddflow-gap"]` |  |
| `schedule.dx_priority` | `8` |  |
| `schedule.bug_priority` | `10` |  |
| `schedule.dx_tags` | `["dx"]` |  |
| `schedule.dx_id_prefix` | `"DX-"` |  |
| `schedule.blocked_after_s` | `600` |  |
| `schedule.resources` | `[]` |  |
| `schedule.repos` | `[]` |  |
| `scheduler.tick` | `"lazy"` | `lazy` \| `off` |
| `scheduler.tick_budget_s` | `10` |  |
| `scheduler.tick_min_interval_s` | `30` |  |
| `scheduler.max_fires_per_tick` | `5` |  |
| `scheduler.claim_ttl_s` | `3600` |  |
| `scheduler.clock_skew_s` | `300` |  |
| `scheduler.pause_after_failures` | `3` |  |
| `scheduler.facts_max_git_calls` | `6` |  |
| `scheduler.facts_churn_exclude` | (long: see `ddflow config --explain`) |  |
| `self_assessment.auto_file` | `true` |  |
| `sensitivity.scan_at_write` | `true` |  |
| `sensitivity.model_allowed` | `[]` |  |
| `sensitivity.egress_doors` | `["search", "recall", "brief", "export"]` |  |
| `session.log_prompts` | `true` |  |
| `session.redact_patterns` | (long: see `ddflow config --explain`) |  |
| `session.redact_extra` | `[]` |  |
| `session.redact_lookup_network` | `true` |  |
| `session.brief_max_tokens` | `1200` |  |
| `session.rules_charter_tokens` | `300` |  |
| `session.rules_charter_title_chars` | `100` |  |
| `session.claim_rules_reserved` | `2` |  |
| `session.brief_lesson_count` | `4` |  |
| `session.context_budget_tokens` | `40000` |  |
| `session.context_budget` | `{}` |  |
| `session.start_notice_reserve_tokens` | `100` |  |
| `session.start_bytes_per_token` | `4.0` |  |
| `session.first_call` | `true` |  |
| `session.first_call_max_tokens` | `600` |  |
| `session.replay_verify_diffs` | `true` |  |
| `session.progress_after_complete` | `"on"` | `on` \| `phase` \| `off` |
| `session.compaction_digest_chars` | `2000` |  |
| `session.inflight_note` | `true` |  |
| `session.stop_at_end` | `"auto"` | `auto` \| `off` |
| `session.interrupted_close_max` | `20` |  |
| `session.previous_session_chars` | `600` |  |
| `session.agent_rotate_tokens` | `250000` |  |
| `session.claude_autocompact_window` | `0` |  |
| `session.claude_autocompact_pct_override` | `0` |  |
| `session.agent_brief_max_chars` | `9000` |  |
| `session.agent_brief_budget_share` | `0.1` |  |
| `session.agent_brief_min_chars` | `4000` |  |
| `session.agent_brief_lean_chars` | `6000` |  |
| `session.agent_brief_off` | `[]` |  |
| `session.agent_brief_decisions` | `6` |  |
| `session.agent_brief_decision_chars` | `8000` |  |
| `session.agent_brief_pin_decisions` | `[]` |  |
| `session.report_commits` | `20` |  |
| `session.report_note_chars` | `200` |  |
| `session.report_title_chars` | `100` |  |
| `session.report_summary_chars` | `120` |  |
| `session.report_brief_chars` | `200` |  |
| `session.report_test_files` | `12` |  |
| `session.agent_brief_lessons` | `3` |  |
| `session.agent_brief_extra` | `""` |  |
| `slo.target_command_p95_s` | `2.0` |  |
| `slo.target_gate_p90_s` | `300.0` |  |
| `slo.target_queue_age_s` | `600.0` |  |
| `slo.target_unavailable_rate` | `0.25` |  |
| `slo.target_stuck_lanes` | `2` |  |
| `slo.target_ci_false_red_rate` | `0.1` |  |
| `slo.target_log_events_per_item` | `30.0` |  |
| `slo.target_review_finding_rate` | `0.6` |  |
| `slo.burn_rate_window_s` | `2592000` |  |
| `slo.burn_rate_exhaust_s` | `3600.0` |  |
| `smoke.enabled` | `true` |  |
| `smoke.budget_s` | `60` |  |
| `smoke.on_unavailable` | `"unavailable"` | `unavailable` \| `refuse` |
| `smoke.probe` | `true` |  |
| `smoke.ruff_command` | `"ruff"` |  |
| `smoke.bandit_command` | `"bandit -q -ll"` |  |
| `smoke.test_command` | `"python -m pytest -q -x"` |  |
| `spawn.enabled` | `false` |  |
| `spawn.max_total_budget_usd` | `20.0` |  |
| `spawn.kill_file` | `".ddflow/local/spawn.off"` |  |
| `spawn.event_log_bytes` | `1000000` |  |
| `spawn.max_resumes` | `3` |  |
| `spawn.allow_blocking` | `false` |  |
| `spawn.keep_ended` | `50` |  |
| `spawn.brief_max_age_s` | `604800` |  |
| `spawn.list_rows` | `20` |  |
| `spawn.route_order` | `["native", "process", "manual"]` |  |
| `spawn.max_children` | `3` |  |
| `spawn.max_starts` | `0` |  |
| `spawn.tmux_binary` | `"tmux"` |  |
| `spawn.tmux_scope` | `[]` |  |
| `spawn.tmux_socket_prefix` | `"ddflow"` |  |
| `spawn.tmux_columns` | `200` |  |
| `spawn.tmux_rows` | `50` |  |
| `spawn.tmux_steer_max_bytes` | `4000` |  |
| `spawn.tmux_capture_lines` | `200` |  |
| `spawn.tmux_log_tail_bytes` | `65536` |  |
| `spawn.tmux_timeout_s` | `10.0` |  |
| `spawn.max_depth` | `1` |  |
| `spawn.default_profile` | `""` |  |
| `spawn.require_model` | `true` |  |
| `spawn.require_budget_cap` | `true` |  |
| `spawn.where` | `"auto"` | `auto` \| `local` \| `remote` |
| `spawn.result_chars` | `4000` |  |
| `spawn.wait_timeout_s` | `600` |  |
| `spawn.wait_poll_s` | `5` |  |
| `spawn.brief_chars` | `4000` |  |
| `status_report.enabled` | `true` |  |
| `status_report.interval_s` | `3600` |  |
| `status_report.while_idle` | `false` |  |
| `status_report.urgent` | `true` |  |
| `status_report.sections` | `[]` |  |
| `status_report.checklist` | `[]` |  |
| `status_report.recover` | `true` |  |
| `status_report.in_brief` | `true` |  |
| `status_report.brief_chars` | `2000` |  |
| `status_report.retry_s` | `600` |  |
| `store.stale_index_days` | `7.0` |  |
| `store.index_touch_s` | `86400.0` |  |
| `submodules.cross_lease` | `"refuse"` | `refuse` \| `warn` \| `off` |
| `submodules.verify_tree` | `"refuse"` | `refuse` \| `warn` \| `off` |
| `suites.max_concurrent` | `0` |  |
| `suites.cores_per_suite` | `96` |  |
| `suites.load_ceiling_per_core` | `0.35` |  |
| `suites.load_poll_s` | `2.0` |  |
| `suites.max_wait_factor` | `3.0` |  |
| `suites.overdue_share` | `0.5` |  |
| `suites.agent_share` | `0.5` |  |
| `suites.default_cost_s` | `600.0` |  |
| `suites.cost_runs` | `20` |  |
| `suites.failed_first` | `true` |  |
| `suites.failed_first_max_ids` | `50` |  |
| `suites.class_patterns` | (long: see `ddflow config --explain`) |  |
| `suites.record_durations` | `true` |  |
| `suites.durations_keep` | `5` |  |
| `suites.durations_max_mb` | `8.0` |  |
| `swarm.w_critical` | `3.0` |  |
| `swarm.w_fit` | `2.0` |  |
| `swarm.w_cost` | `1.0` |  |
| `swarm.w_rework` | `1.5` |  |
| `swarm.w_queue` | `0.5` |  |
| `swarm.w_headroom` | `1.0` |  |
| `swarm.headroom_floor_usd` | `0.0` |  |
| `swarm.fit_margin` | `0.1` |  |
| `swarm.cost_ref_usd` | `1.0` |  |
| `swarm.rework_ref` | `1.0` |  |
| `swarm.queue_ref_s` | `3600` |  |
| `swarm.max_lanes` | `4` |  |
| `swarm.family_cap` | `3` |  |
| `swarm.hedge_max` | `1` |  |
| `swarm.default_min_trust` | `0` |  |
| `swarm.conformance_min_level` | `0` |  |
| `swarm.explore_share` | `0.1` |  |
| `swarm.explore_min_n` | `5` |  |
| `swarm.bug_window_s` | `604800` |  |
| `swarm.conformance_min_accuracy` | `0.9` |  |
| `swarm.conformance_min_calls` | `5` |  |
| `swarm.conformance_idle_s` | `120.0` |  |
| `swarm.conformance_lease_wait_s` | `90.0` |  |
| `swarm.conformance_tools` | (long: see `ddflow config --explain`) |  |
| `swarm.conformance_max_age_s` | `2592000` |  |
| `swarm.seed_max_tokens` | `1500` |  |
| `swarm.seed_max_decisions` | `8` |  |
| `swarm.seed_max_rules` | `7` |  |
| `swarm.seed_max_lessons` | `6` |  |
| `swarm.seed_entry_chars` | `600` |  |
| `swarm.seed_item_chars` | `1500` |  |
| `swarm.seed_handoff_chars` | `1200` |  |
| `swarm.dispatch_note_chars` | `500` |  |
| `swarm.dispatch_why_items` | `5` |  |
| `swarm.launch_enabled` | `false` |  |
| `swarm.launch_templates_file` | `".ddflow/local/lane-templates.toml"` |  |
| `swarm.launch_max_budget_usd` | `5.0` |  |
| `swarm.budget_stop_enabled` | `true` |  |
| `swarm.budget_warn_fraction` | `0.5` |  |
| `swarm.budget_stop_grace_s` | `10.0` |  |
| `swarm.remote_exclude` | `[".ddflow", ".env", "**/.env"]` |  |
| `swarm.remote_bundle_max_bytes` | `104857600` |  |
| `swarm.remote_return_max_bytes` | `52428800` |  |
| `swarm.remote_return_max_commits` | `200` |  |
| `swarm.remote_git_timeout_s` | `120` |  |
| `swarm.remote_scan_max_blob_bytes` | `1048576` |  |
| `swarm.remote_scan_batch_files` | `64` |  |
| `swarm.remote_branch_prefix` | `"swarm/remote/"` |  |
| `swarm.remote_seed_name` | `"SEED.md"` |  |
| `swarm.remote_proposals_max` | `5` |  |
| `swarm.remote_proposal_chars` | `400` |  |
| `swarm.remote_proposals_max_bytes` | `65536` |  |
| `swarm.remote_ssh_argv` | `["ssh"]` |  |
| `swarm.remote_ssh_timeout_s` | `60` |  |
| `swarm.remote_ssh_connect_timeout_s` | `15` |  |
| `swarm.remote_copy_timeout_s` | `600` |  |
| `swarm.remote_lanes_root` | `"ddflow-lanes"` |  |
| `swarm.remote_detail_chars` | `200` |  |
| `sync.notify` | `"relevant"` | `off` \| `relevant` \| `all` |
| `sync.relevant_commits` | `1` |  |
| `test.command` | `""` |  |
| `test.whole_suite` | `"when-unselectable"` | `when-unselectable` \| `allow` \| `refuse` |
| `test.max_failures` | `20` |  |
| `test.line_chars` | `200` |  |
| `test.tail_lines` | `30` |  |
| `test.max_chars` | `4000` |  |
| `test.keep_runs` | `10` |  |
| `test.timeout_s` | `0` |  |
| `test.rerun_max` | `100` |  |
| `test.detach_after_s` | `60` |  |
| `test.advise` | `true` |  |
| `test.detach_grace_s` | `120` |  |
| `test_runner.kind` | `"auto"` | `auto` \| `pytest` \| `go` \| `cargo` \| `jest` \| `ctest` \| `junit` \| `custom` |
| `test_runner.match` | `""` |  |
| `test_runner.narrow_command` | `""` |  |
| `test_runner.collect_command` | `""` |  |
| `test_runner.unlimited_failures` | `""` |  |
| `test_runner.stops_by_default` | `false` |  |
| `test_runner.stop_pattern` | `""` |  |
| `test_runner.result_format` | `"auto"` | `auto` \| `go` \| `cargo` \| `jest` \| `ctest` \| `tap` \| `junit-xml` \| `json-lines` \| `regex` |
| `test_runner.failure_regex` | `""` |  |
| `test_runner.ignore_pattern` | `""` |  |
| `test_runner.pass_regex` | `""` |  |
| `test_runner.failed_exit` | `0` |  |
| `test_runner.id_separator` | `" "` |  |
| `test_runner.json_test_field` | `""` |  |
| `test_runner.json_status_field` | `""` |  |
| `test_runner.json_fail_value` | `""` |  |
| `tmp.root` | `""` |  |
| `tmp.allow_system` | `false` |  |
| `tmp.max_bytes` | `5368709120` |  |
| `tmp.cache_in_project` | `true` |  |
| `tmp.cache_max_bytes` | `10737418240` |  |
| `tmp.tests_in_project` | `true` |  |
| `tmp.pytest_keep` | `1` |  |
| `tmp.keep_failed_hours` | `24` |  |
| `tmp.spill_env` | `[]` |  |
| `tmp.spill_unrelocatable` | `[]` |  |
| `tmp.spill_globs` | `["*tool-output*"]` |  |
| `tmp.spill_max_bytes` | `1073741824` |  |
| `tree.depth` | `3` |  |
| `tree.max_rows` | `0` |  |
| `triggers.max_fires_per_hour` | `10` |  |
| `upgrade.skew` | `"refuse"` | `refuse` \| `warn` \| `off` |
| `upgrade.skew_notice` | `"once"` | `once` \| `always` \| `off` |
| `upgrade.backup` | `"local"` | `local` \| `snapshot` \| `none` |
| `upgrade.backup_keep` | `10` |  |
| `upgrade.config_changes` | `"agent"` | `agent` \| `ask` \| `operator` |
| `upgrade.auto` | `"check"` | `off` \| `check` \| `safe` |
| `upgrade.on_start` | `"safe"` | `off` \| `check` \| `safe` |
| `upgrade.start_timeout_s` | `10.0` |  |
| `upgrade.release_check` | `"on"` | `on` \| `off` |
| `upgrade.check_interval_h` | `24.0` |  |
| `upgrade.index_url` | `""` |  |
| `upgrade.prereleases` | `false` |  |
| `upgrade.self` | `"ask"` | `ask` \| `operator` \| `auto` |
| `upstream_gh.error_max` | `400` |  |
| `verify.stack` | `""` |  |
| `verify.stacks_dir` | `".ddflow/stacks"` |  |
| `verify.build_cmd` | `""` |  |
| `verify.smoke_cmd` | `""` |  |
| `verify.lock_check_cmd` | `""` |  |
| `verify.test_cmd` | `""` |  |
| `verify.filed_needs_match` | `"exact"` | `exact` \| `superset` |
| `verify.filed_max_records` | `500` |  |
| `verify.no_claim_phrases` | (long: see `ddflow config --explain`) |  |
| `wait.max_call_seconds` | `240` |  |
| `wake.sink` | `""` |  |
| `wake.inbox_agent` | `""` |  |
| `wake.command` | `""` |  |
| `wake.command_timeout_s` | `30.0` |  |
| `wake.steer` | `""` |  |
| `wake.max_payload_chars` | `2000` |  |
| `wake.subscriptions` | `{}` |  |
| `wake.new_ask` | `true` |  |
| `wake.approval` | `true` |  |
| `wake.approval_reasons` | (long: see `ddflow config --explain`) |  |
| `wake.approval_window_s` | `86400` |  |
| `wake.resume_ended` | `true` |  |
| `watch.allowed_hosts` | `[]` |  |
| `watch.allowed_commands` | `[]` |  |
| `watch.timeout_s` | `10` |  |
| `watch.max_bytes` | `200000` |  |
| `watch.max_value_chars` | `512` |  |
| `watch.max_per_tick` | `10` |  |
| `watch.min_interval_s` | `3600` |  |
| `watch.silent_after_reads` | `3` |  |
| `waves.auto_stamp` | `true` |  |
| `work.dir` | `".ddflow/local/work"` |  |
| `work.max_bytes` | `104857600` |  |
| `work.scan_max_files` | `20000` |  |
| `work.list_max` | `50` |  |
| `worktree.enabled` | `true` |  |
| `worktree.root` | `".ddflow/worktrees"` |  |
| `worktree.branch_prefix` | `"ddflow/"` |  |
| `worktree.base_ref` | `""` |  |
| `worktree.merge_strategy` | `"no-ff"` | `no-ff` \| `ff-only` \| `squash` |
| `worktree.remove_on_merge` | `true` |  |
| `worktree.dispose_finished` | `true` |  |
| `worktree.sweep_min_age_s` | `3600` |  |
| `worktree.removal_wait_s` | `600.0` |  |
| `worktree.salvage_dir` | `".ddflow/local/salvage"` |  |
| `worktree.salvage_keep_days` | `30` |  |
| `worktree.sweep_interval_s` | `900` |  |
| `worktree.stash_retries` | `4` |  |
| `worktree.stash_retry_pause_s` | `0.25` |  |
| `worktree.merge_wait_s` | `600.0` |  |
| `worktree.max_parallel` | `0` |  |
| `worktree.sync_before_start` | `true` |  |
| `worktree.auto_sync` | `true` |  |
| `worktree.auto_sync_when` | `"both"` | `claim` \| `gate` \| `both` |
| `worktree.auto_sync_strategy` | `"merge"` | `merge` \| `rebase` |
| `worktree.auto_sync_refuse_on_conflict` | `true` |  |
| `worktree.adopt_existing` | `true` |  |
| `worktree.local_files` | `[]` |  |
| `worktree.behind_ignore_globs` | `[".ddflow/"]` |  |

</details>
<!-- ddflow:end README/knobs -->

## Id schemes

Every id ddflow mints comes from a template in `[ids]`, one per record kind (decision
D-id-schemes-final). The defaults reproduce the ids ddflow has always minted, so a project
that sets nothing sees no change and an existing log replays exactly; a recorded id is never
renamed, and a changed template applies to records created afterwards.

| Kind | Default | Example |
|---|---|---|
| `bug`, `lesson`, `research`, `decision`, `memory`, `job` | `{prefix}{hash}` | `B9c56de9d58` |
| `session` | `s{time}-{pid}` | `s20261005T225456-2195563` |
| `fix_task` / `fix_task_followup` | `fix-{parent}` / `fix-{parent}-{seq}` | `fix-B9c56de9d58`, `fix-B9c56de9d58-2` |
| `promotion` | `promote-{env}-{seq}` | `promote-staging-1` |
| `ci_bug` | `Bci-{slug}-{digest}` (stable) | `Bci-tests-test-x-py-9f1c2a7b3d` |
| `split_child` | `{parent}.{seq}` | `P.T.2` |
| `imported_phase` / `imported_task` | `{user-text}` / `{phase}.{slug}` | `SESSION-ONE`, `P1.do-it` |

Tokens: `{prefix}` (the kind's letter), `{seq}`, `{date}`, `{time}`, `{pid}`, `{slug}`,
`{hash}`, `{parent}`, `{phase}`, `{env}`, `{user-text}`, `{digest}`. A template must hold a
source of uniqueness -- `{seq}`, `{hash}`, or `{time}` with `{pid}` -- or `{digest}`, which
makes it stable (the same content maps to the same id) and then allows only content
tokens. Two kinds are exempt: `fix_task`, minted once per bug, is unique by its `{parent}`,
and the imported kinds carry names the importer already makes unique. Outside its tokens a
template may hold ASCII letters (either case), digits, `.`, `_` and `-` only, because an id
is a file name, a branch name and a glob token. `ddflow config --set ids.bug "BUG-{seq}"`
sets one; an invalid template (`BUG-{date}`: nothing makes it unique) is refused, exit 3;
one in a file is warned about, named by `ddflow doctor`, and the default stays in effect.
`[bugs].phase`, the one fixed id, is held to the same characters.

Every place that mints a record id goes through one id service (`ddflow/core/ids.py`); a
ratchet test fails on a module that builds one of those ids by hand (the shapes the service
replaced: salted hashes, `fix-`/`promote-`/`Bci-` ids, session stamps, split children) or
reads a kind back from such a prefix. A minted id is checked against every
id the log holds -- and a key against every key, again under the log's lock as the record
is written -- and, when taken, gets `-2`, `-3`; a `{seq}` is the highest number that
template has used plus one, never reused. A stable template (`{digest}`) returns the same
id for the same content -- the same failing CI check is one bug while it is open -- and is
refused when the id is held by a record of another kind. When a kind whose shipped id has
no `{seq}` is given a `{seq}` template (`bug = "BUG-{seq}"`), the record keeps the internal
id ddflow always minted (`B9c56de9d58`), which every event names, and `BUG-1` is its KEY,
recorded on its event (`key`); resolving keys wherever an id is accepted is the aliases
task's.
