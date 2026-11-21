# Configuration

How configuration works and the id schemes. The generated knob table stays in the README. Part of the ddflow [README](../../README.md); the reference moved out of it by D-readme-split. Every heading here keeps the anchor it had in the README.

## Configuration

675 knobs across 60 sections, every one documented in place and listed, with its default
and its values, in the [table below](../../README.md#all-knobs):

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
is a typo in ddflow's own source tree, where the config and the code are one commit. `ddflow config --set` refuses an unknown knob (exit 1) or an invalid
value of a known one (exit 3, naming the key) outright, before writing. A map or list knob (`list[str]`, `dict[str, str]`) given by environment as JSON
refuses a non-string element instead of casting it (`null` is not the string `"None"`).
A test asserts every knob carries documentation, so the reference cannot rot.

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
`ci-merge-output-...` for the after-merge check), by the same writer as the gate run logs, so
only the newest 10 per item and kind are kept and the directory is machine-local and never
committed. The text is redacted like the other logs and bounded by `[ci].log_max_bytes` (default
5000000: a longer output keeps its first and last half with a line saying what was left out). The
path is in the failure message (`ci: full output: <path>`), in the result (`output_log`), in the
`ci.result` event of the after-merge check, in the ci gate's evidence note and in the merge
queue's line; `ddflow ci log [item]` lists the newest. The merge queue keeps its own log per entry
(`.ddflow/local/mergequeue/logs`), now redacted and bounded the same way. A gate that runs
`ddflow ci run` as its command keeps, in its own run log, only what that command printed: read the
`ci: full output:` line in it.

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
markers are generated and stay in the README). `ddflow docs check` validates them like any typed
document: the README must keep its front-door sections in order, and a guide may not skip a
heading level. What keeps the generated tables true is not this registration but the checks that
already exist: the five staleness tests (`tests/test_readme_toc.py`, `test_readme_command_table.py`,
`test_readme_agents_table.py`, `test_readme_tool_table.py`, `test_readme_knob_table.py`) fail when a
region differs from what its generator renders, the generators refuse to rewrite a region edited
by hand unless told to discard the edit, and the commit hook refuses a staged region whose body was
edited (`[enforce].generated_views`). Rewrite a region with `ddflow pins regenerate --only <recipe>`.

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
