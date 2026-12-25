"""The `[gates]` section: its dataclass, the values it accepts and its knob docs.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, knob
from ._kinds import kind_pipelines_problem


@declare("gates")
@dataclass
class GatesConfig:
    """The per-task and per-phase quality pipelines."""

    max_run_timeout_s: int = knob(
        21600,
        doc="The longest a single `gate run <id> <gate> --timeout N` (or the MCP `timeout` parameter, or `ddflow ci run --timeout N`) may ask a command gate to run, in seconds. A run needs the override on a loaded host without anyone editing the shared `[ci].timeout_s` / gate timeout; a larger request is refused (exit 3) naming this knob, so one agent cannot hold the host suite lock for days.",
    )
    record_kill_facts: bool = knob(
        True,
        doc="A gate run or review ended by SIGTERM, SIGHUP or SIGINT records WHO sent the signal in its `unavailable`/`partial` evidence (`kill`: signal, sender_pid, sender_comm, sender_ancestry up to five names, owner_alive, elapsed_s, lost_s; `sender: unknown` when it cannot be read), taking the signals with `sigtimedwait` on a watcher thread instead of a Python handler (Linux; elsewhere the plain handler runs and the sender is `unknown`). `ddflow metrics killed --since 7d` groups the kills by sender and gate. Off keeps only `terminated_by` and the plain handler.",
    )
    task_pipeline: list[str] = knob(
        factory=lambda: [
            "research",
            "rules",
            "implement",
            "rubber_duck",
            "critic",
            "standards",
            "unit_tests",
            "bug_hunt",
            "dedupe",
            "merge",
        ],
        doc="Ordered gate ids every TASK passes through. Reorder or trim per project; ids must exist in [gate.*] definitions.",
    )
    doc_pipeline: list[str] = knob(
        factory=lambda: ["rules", "implement", "standards", "dedupe", "merge"],
        doc="Ordered gate ids a DOC item passes through (`task add --kind doc`): documents and generated output, so no unit_tests, critic or bug hunt. `[gates].kind_pipelines.doc` replaces it. `required` gates still bind when they appear here.",
    )
    doc_globs: list[str] = knob(
        factory=lambda: ["docs/**", "*.md", "**/*.md"],
        doc="A TASK (or `research` item) whose ACTUAL changed paths ALL fall inside these runs `doc_pipeline` and needs no cross-family reviewer: a research or documentation task made without `--kind doc` (the MCP `task_add` has none) would otherwise need `unit_tests` and an independent reviewer for work that changed no code. The diff decides, never the declared globs (a required gate is not excused by what a task says it will touch); with no readable diff the task pipeline applies. One path outside them keeps the task pipeline, and so does a `research` item whose kind `[gates].kind_pipelines` names itself. Empty turns it off.",
    )
    phase_pipeline: list[str] = knob(
        factory=lambda: [
            "research",
            "tasks",
            "unit_tests",
            "bug_hunt",
            "dedupe",
            "live_test",
            "corrections",
            "docs",
            "merge",
        ],
        doc="Ordered gate ids every PHASE passes through. 'tasks' is the fan-out point where member tasks run (in parallel where dependencies allow). 'docs' reviews and updates the documentation for everything the phase changed, before it merges.",
    )
    kind_pipelines: dict[str, list[str]] = knob(
        factory=dict,
        doc='Per item-kind gate pipelines that replace the built-in one: a table from an item kind (task, phase, bug, doc, research, job) to its ordered gate ids, e.g. { doc = ["implement", "merge"] }. A kind not named here runs `task_pipeline` (`phase_pipeline` for a phase); a promotion task keeps `promotion_pipeline`. Empty by default; a `doc` item (`task add --kind doc`) runs `doc_pipeline` unless this names it. `ddflow workflow` lists each kind that differs, and `--json` every kind\'s effective pipeline.',
        check=kind_pipelines_problem,
    )
    required: list[str] = knob(
        factory=lambda: [
            "implement",
            "unit_tests",
            "merge",
        ],
        doc="Gates whose failure BLOCKS completion. Everything else records its outcome and lets the pipeline continue — advisory vs blocking is an explicit field, never a convention.",
    )
    merge_blocked_by_failed: list[str] = knob(
        factory=lambda: ["ci"],
        doc="Gates whose latest outcome FAILED, or was skipped over a failed run, makes `ddflow merge` refuse the item: landing it can turn the base red. The way past is a run that passes, or `gate record --outcome unavailable|partial --reason`. Empty turns the check off.",
    )
    unavailable_is_failure: bool = knob(
        False,
        doc="If true, a gate that could not run (tool missing, endpoint down) blocks like a failure. Default false, but UNAVAILABLE is always recorded distinctly and NEVER as a pass — that distinction is the point.",
    )
    standards_needs_reviewer: bool = knob(
        True,
        doc="If true (default), a `standards` pass recorded with no reviewer identity (no `--reviewer-model`, no verified roborev job, no declared family) is recorded `partial`, never `passed`: without a reviewer family or tier it cannot meet the reviewer-independence rule, so merge refuses it until the pass is re-recorded naming the reviewer that ran (`--reviewer-model`) or the operator sets the gate aside (`ddflow gate skip`). False records the pass as typed. Change it for the project (`ddflow config --set gates.standards_needs_reviewer false`), for this machine (add --local), per run (DDFLOW_GATES_STANDARDS_NEEDS_REVIEWER), or over MCP with `ddflow_configure`.",
    )
    allow_skip_with_reason: bool = knob(
        True,
        doc="Permit `ddflow gate skip <id> --reason '...'`. The reason is mandatory and is recorded in the event log, so a skip is auditable rather than invisible.",
    )
    skip_followup: str = knob(
        "auto",
        doc="When a gate is recorded skipped (`ddflow gate skip <id> <gate> --reason ...`, or a hand-recorded `outcome=skipped`), `auto` files ONE future follow-up task whose scope is ONLY to re-run that gate on that item later (run `ddflow gate run <id> <gate>` and record the honest outcome); the follow-up is the log entry, the reminder and the effort to re-run the gate -- not to repair the gate-check code nor to redo the item's payload. It is dropped when the item is abandoned, and settles when the gate is re-recorded non-skipped; when the item completes it settles too, except the follow-up of a REQUIRED gate still skipped, which outlives the completion as the item's open skip debt until the gate is re-recorded non-skipped or the follow-up is abandoned (waived). `warn` reports the follow-up in the skip output and files nothing; `off` does neither. A skip today records nothing extra: only `auto` adds the follow-up.",
        choices=("auto", "warn", "off"),
        strictest=("auto", "always files the follow-up, so a skipped gate is never forgotten"),
    )
    require_outcome: bool = knob(
        True,
        doc="Every gate in the pipeline must carry SOME recorded outcome before an item completes — passed, failed, unavailable, partial, or an explicit `gate skip --reason`. Silence is not a pass, for the same reason UNAVAILABLE is not. With this false, `required` alone blocks and the other gates become documentation. Default true: the fixed order is the point of the pipeline.",
    )
    enforce_order: str = knob(
        "warn",
        doc="What `gate record` does when an EARLIER pipeline gate has no outcome yet: 'warn' (record it, say so), 'block' (refuse), 'off'. Default 'warn' — reviewing before the tests run is sometimes deliberate, skipping research entirely never is, and `require_outcome` is what catches the latter.",
        choices=("warn", "block", "off"),
        strictest=("block", "a gate recorded out of order is refused"),
    )
    promotion_pipeline: list[str] = knob(
        factory=lambda: ["unit_tests", "merge"],
        doc="Ordered gate ids a PROMOTION task passes through ([flow].environments). Short by default: a promotion carries work that already passed its own pipeline, so re-running research and review on it measures nothing. Add a human gate here to require a person's sign-off on a deploy.",
    )
    rate_min_runs: int = knob(
        5,
        doc="How many DECISIVE runs a gate needs before its failure rate is judged. One failure out of one run is 100% and means nothing, so a low value turns a new gate's first red into a finding — which is the crying-wolf failure this check exists to prevent. A skipped gate is not a run.",
    )
    rate_max_fail: float = knob(
        0.9,
        doc="Failure rate (0.0-1.0) at which a gate is reported as failing on nearly everything. 'A gate that fails on everything is worse than no gate: it trains the next reader to skip it.' At or above this, the gate is flaky or measuring a moving target and re-running it will not converge -- the remedy is to repair the gate, not the work.",
    )
    evidence_required: list[str] = knob(
        factory=lambda: [
            "unit_tests",
            "rubber_duck",
            "critic",
            "standards",
            "docs",
        ],
        doc="Gates that must attach evidence (command, exit code, output digest) for their outcome to count. A bare 'it passed' from these gates is rejected.",
    )
    unit_tests_scope: str = knob(
        "selected",
        doc="What the unit_tests gate of a BUG FIX or SMALL task runs (decision D-gate-economy 1): 'selected' (default) runs only the tests its change reaches -- `ddflow tests --item <id>`, plus the regression tests of the bugs it fixes -- and lists in the evidence which ran and why; 'full' runs the whole suite for every item. Selected only once the item's `ci` gate -- the whole suite, or with `[ci].tests_scope = 'selected'` its own selection (this gate then runs only the tests of ITS selection that ci did not take, normally none; with a scoped ci any item, not only a bug fix or small task), on the branch merged with the base -- has PASSED on the clean commit its tree holds now (ci tests the committed HEAD) (a fix spent about 2.1 full-suite runs of 12 minutes each before this). The whole suite is never started unasked (B-unit-tests-gate-defaults-to-whole-suite): with no such ci the gate refuses and says to rerun ci, and where only a fallback would take the whole suite (a larger task, a failed ci, a changed hub module, no test reaches the change, git cannot say what changed, a command that cannot be narrowed) and the scheduled run can judge the suite, the tests the change reaches run now, a pass is recorded PARTIAL, never passed, and the whole suite is left to the scheduled run. It runs here only for 'full', for a phase or a promotion, with `[ci].full_suite_interval_s = 0` (no scheduled run), for a suite the scheduled run cannot judge (no `[test_runner]` adapter reads the command, such as `make check` or `npm test`; a command or test config that leaves tests out; an item with no branch to merge) or for --force on the run, and says so before it starts. Change it for the project (`ddflow config gates.unit_tests_scope full`), for this machine (add --local), per run (DDFLOW_GATES_UNIT_TESTS_SCOPE), or over MCP with `ddflow_configure`.",
        choices=("selected", "full"),
        strictest=(
            "full",
            "runs the whole suite at the gate, so nothing a selection misses can pass it",
        ),
    )
    unit_tests_small_lines: int = knob(
        150,
        doc='A task with fewer changed lines than this (added plus removed since its base, `.ddflow/` excluded; default 150) is SMALL, and its unit_tests gate runs only the selected tests under `gates.unit_tests_scope = "selected"`. A bug-fix task is selected whatever its size. 0 = no task is small (bug fixes still are).',
    )
    unit_tests_max_files: int = knob(
        100,
        doc="The most test files a selected unit_tests run (and `ddflow tests --item`) takes (default 100; 0 = no bound). Past it the farthest tests are cut -- two-hop importers first, then direct importers, never a test the change itself touches or one that declares `GOVERNS` for a changed path (those run on top of the bound) -- and the cut set is recorded in the gate evidence. The whole suite still runs in the merge queue, on the integration cadence and at phase end (D-test-economy-r2).",
    )
    unit_tests_hub_importers: int = knob(
        100,
        doc="A module imported by this many files or more (default 100; 0 = no hubs) is a HUB: the selection's import walk does not continue through it (a test that only reaches the change by importing a hub is not selected), and a change to a hub itself runs the whole suite, since it reaches everything. Raise it to select more, lower it to select less.",
    )
    unit_tests_max_hops: int = knob(
        2,
        doc="How far along the import graph a test still counts as reaching a change (default 2): it imports the changed module (1), or imports a module that does (2). Unbounded, the layer that imports everything makes every test reach every module.",
    )
    unit_tests_name_max_tests: int = knob(
        30,
        doc="A distinctive identifier the change defines, edits or removes selects the tests that spell it, unless more than this many tests do (default 30): then it is a word, not a name.",
    )
    unit_tests_reads_index: str = knob(
        "on",
        doc="Whether a selected run (the unit_tests gate, `ddflow ci run`, `ddflow tests --item`) also takes the tests that READ a changed file (GM-test-reads-index). A test opens a doc, a template, a golden snapshot or the README by its path, never by an import, so a change to one of them selected no test and two red mains came through that. 'on' (default): a static index of the paths every test source reads (`ROOT / \"docs\" / \"x.md\"`, `open(...)`, a glob, a path literal, the golden snapshot a test owns) selects the tests that read a changed path, each with the reason `reads <path>`; a path read by more tests than `unit_tests_max_files` keeps the ones that name it most exactly and reports the rest as cut. 'off': selection follows imports, names and declarations only, as before. Change it for the project (`ddflow config gates.unit_tests_reads_index off`), for this machine (add --local), per run (DDFLOW_GATES_UNIT_TESTS_READS_INDEX), or over MCP with `ddflow_configure`.",
        choices=("on", "off"),
        strictest=("on", "a change to a file a test reads selects that test"),
    )
    inert_change_tier: str = knob(
        "python",
        doc="Which changes alter no behaviour and so skip the cross-family review, the whole-suite ci and every test no changed file reaches (DX-docs-comment-only-skip-by-default). 'python' (default): documents-only tasks run the documents pipeline, and a change to Python files only that parses the same (format or comments) skips the cross-family review and ci and runs a selected test run. 'on' and 'docs' are opt-in until their known gaps are closed (DX-docs-inert-tier-default-on). 'on': documents, ddflow's own log layer, and source edits that are comment-only, format-only or docstring-only, judged per language (Python by its parse tree, other languages by `inert_languages` and the built-in C-like, Go, Rust, JavaScript/TypeScript and JVM/.NET descriptors; a language with none is code). A test that READS a changed file still runs. 'docs': documents only; every source edit, a comment included, is code and runs the project's own pipeline. 'off': no inert tier at all (what `doc_globs` selects as a documents task still applies). Anything but these values reads as 'off'. Change it for the project (`ddflow config gates.inert_change_tier docs`), for this machine (add --local), per run (DDFLOW_GATES_INERT_CHANGE_TIER), or over MCP with `ddflow_configure`.",
        choices=("on", "docs", "python", "off"),
        strictest=("off", "no source edit is inert; only a doc_globs documents task skips tests"),
    )
    inert_languages: list[str] = knob(
        factory=list,
        doc="Your own languages for the inert tier (`inert_change_tier` = on), added to the built-in descriptors and taking precedence over them. One entry per language, `NAME;SUFFIXES;LINE;BLOCK;DOC`: SUFFIXES, LINE (whole-line comment openers) and DOC (doc-comment openers) are comma lists, BLOCK is comma-listed `OPEN|CLOSE` pairs, e.g. `ruby;.rb,.rake;#;=begin|=end` or `sql;.sql;--;/*|*/`. Only a whole-line comment edited in place is ever judged inert, and a file that may hold a multi-line string never is. A name with no suffixes (`go;`) withdraws that built-in language, whose files then count as code. A malformed entry is skipped, so its files stay code. A language with no descriptor is always code.",
    )
    inert_directives: list[str] = knob(
        factory=list,
        doc="Extra regular expressions (case-insensitive, searched in a comment) for comments a tool of yours reads, added to the built-in list of lint and type suppressions, formatter switches, build constraints, compiler and bundler directives and runner pragmas. A comment edit that matches one is never inert: it can change what a tool does, so the project's pipeline runs. An invalid pattern is skipped.",
    )
    inert_test_paths: list[str] = knob(
        factory=list,
        doc="Path globs that change what the inert tier takes for a test (`inert_change_tier`): a matching file is a test, or a check script, that runs when it reads a changed file (e.g. `checks/**` or `scripts/check_*.py`); `!GLOB` says a matching file is no test. The last matching entry wins; a file no entry matches follows the built-in names (`test_*`, `*_test.*`, `*.spec.*`, a `tests/` directory). A reader the `unit_tests` command cannot be narrowed to adds `ci`. A value that is no list of strings turns the tier off.",
    )
    baseline_red_auto: str = knob(
        "on",
        doc="Whether a ci or unit_tests gate whose every failing test ddflow MEASURED as failing on the base branch too (evidence `baseline.red`), and none of which sits in a file the item changed or reaches by import, is accepted AUTOMATICALLY (decision D-baseline-red-auto-accept): the gate stays `partial` and shows as accepted-baseline-red, never passed; `complete` warns; the coordinator is told through the inbox and the approvals log, naming the test ids; a bug tagged baseline-red is filed or linked by test id. 'on' (default) accepts; 'off' leaves every such partial to a person (`ddflow approve <id> <gate>`). A failed gate, a new failing test, an unavailable probe and a failure in the item's own files are never accepted. Change it for the project (`ddflow config gates.baseline_red_auto off`), for this machine (add --local), per run (DDFLOW_GATES_BASELINE_RED_AUTO), or over MCP with `ddflow_configure`.",
        choices=("on", "off"),
        strictest=("off", "every baseline-red partial waits for a person"),
    )
    baseline_cache_ttl_s: int = knob(
        86400,
        doc="Seconds a measurement of the base branch (which tests fail on one base commit) is reused (default 86400; 0 = never reuse). It is kept per base sha under `.ddflow/local/baseline/`, shared by every item, so a second item costs a comparison, not a run; it expires on its own when the base moves, since a new base has a new sha.",
    )
    baseline_red_rate_warn: int = knob(
        10,
        doc="Automatic baseline-red acceptances in the last 24 hours from which `ddflow doctor` notes that the base branch is red and what to fix (default 10; 0 = never note).",
    )
    baseline_red_notify_to: str = knob(
        "coordinator",
        doc="The inbox (agent name) told, once, when a baseline-red partial is accepted automatically (`[gates].baseline_red_auto`): the message names the item, the gate and the failing test ids and the bug. Empty = no inbox message (the approvals log and `ddflow doctor` still show it).",
    )
    scrub_env: list[str] = knob(
        factory=lambda: [
            "DDFLOW_AGENT",
            "DDFLOW_AGENT_FAMILY",
            "DDFLOW_SESSION_ID",
            "CLAUDE_SESSION_ID",
            "CLAUDE_CODE_SESSION_ID",
        ],
        doc="Environment variables removed from the environment a gate command and the CI command run with. Default: the identity variables ddflow reads (`DDFLOW_AGENT`, `DDFLOW_AGENT_FAMILY`, and the session ids `DDFLOW_SESSION_ID`, `CLAUDE_SESSION_ID`, `CLAUDE_CODE_SESSION_ID`): they name the caller, not the suite, and a shell that exports one made tests that read the caller's identity fail in the gate while passing without it. Add a variable a project's tests must not inherit; list one in `keep_env` to preserve it.",
    )
    keep_env: list[str] = knob(
        factory=list,
        doc='Variables a gate command keeps although `scrub_env` removes them, e.g. `["DDFLOW_AGENT"]` for a gate whose command runs ddflow as the calling agent. Empty by default. `[ci].keep_env` does the same for the CI command alone.',
    )
    pycache_warm: list[str] = knob(
        factory=lambda: ["pytest"],
        doc="Modules a command gate precompiles into its private bytecode cache before the command, with hash-checked pycs, so that each Python process the command starts does not compile them again. A module of the tree is never imported (no project code runs before the command): its whole package is compiled, together with what those sources import from outside the tree. Installed modules are imported once to learn what they load. Name your project's main packages and the test runner here. Only for a command that names one of `[gates].pycache_warm_commands`; recorded in the gate evidence (`pycache_warm`), and never changes the outcome. Empty turns it off.",
    )
    pycache_warm_commands: list[str] = knob(
        factory=lambda: ["pytest", "tox", "nox", "ddflow"],
        doc="Command names that mark a gate command as running Python: a word of the command with one of these base names makes the gate precompile `[gates].pycache_warm` first. Add your own runner (for example `make`) when it starts Python.",
    )
    pycache_warm_timeout_s: int = knob(
        180,
        doc="The longest the precompiling of `[gates].pycache_warm` may take, in seconds, before it is cut and the command runs as without it. 0 turns it off.",
    )
    scrub_secret_names: str = knob(
        "warn",
        doc="What a gate command and the CI command do about secret-shaped variables in the caller's environment (names matching `[gates].secret_name_patterns`: reviewer and provider keys exported into the shell). 'warn' (default) leaves them and records their NAMES, never a value, in the gate's evidence (`env_secret_names`, with `env_secret_mode`) and `ddflow doctor` notes them; 'on' removes them from the child (`[gates].keep_env`, and `[ci].keep_env` for CI, preserve one); 'off' does neither. A gate's command is project code and its output is kept in the committed log, so 'on' stops it reading a key at all; a command that needs one (a nested `ddflow review` with `GEMINI_API_KEY`) lists it in `keep_env`. the environment variable of a knob (`DDFLOW_GATES_SCRUB_SECRET_NAMES`) never matches. Change it for the project (`ddflow config --set gates.scrub_secret_names on`), for this machine (add --local), per run (DDFLOW_GATES_SCRUB_SECRET_NAMES), or over MCP with `ddflow_configure`.",
        choices=("off", "warn", "on"),
        strictest=("on", "secret-shaped variables are removed from every gate and CI child"),
    )
    secret_name_patterns: list[str] = knob(
        factory=lambda: ["_API_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_PASSWD"],
        doc="Name fragments that make an environment variable secret-shaped for `[gates].scrub_secret_names`: a variable whose name contains one, compared case-blind, matches (default `_API_KEY`, `_TOKEN`, `_SECRET`, `_PASSWORD`, `_PASSWD`). Empty = nothing matches. `[gates].keep_env` still preserves a variable that matches.",
    )
    standards_wait_s: int = knob(
        900,
        doc="Seconds `python -m ddflow.services.roborev_branch` (the standards gate's roborev run on the item's COMBINED branch diff) waits for the roborev job before it gives up (default 900; 0 = enqueue and return). A job still running at the limit is left running and reported with its id and `roborev wait --job <id>`: the gate is recorded `unavailable` with that reason, never passed.",
    )
