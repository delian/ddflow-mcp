"""The `[ci]` section: its dataclass, the values it accepts and its knob docs.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, float_between, int_between, knob

#: `[ci].on_merge`'s values.
CI_ON_MERGE_MODES = ("off", "fast", "full")
#: `[ci].tests_scope`'s values.
CI_TESTS_SCOPES = ("selected", "full")
#: `[ci].suite_scope`'s values.
CI_SUITE_SCOPES = ("auto", "off", "required")
#: The bounds of `[ci].tail_chars` and `[ci].log_max_bytes`: a knob that sizes output is bounded
#: on both sides (r-bounded-everything); `services.ci.outlog` clamps to the same numbers.
CI_TAIL_CHARS_RANGE = (100, 200_000)
CI_LOG_BYTES_RANGE = (1_000, 100_000_000)
#: The bounds of the failure-evidence caps `[ci].detail_lines`, `detail_chars`, `detail_tests` and
#: `details_max_chars` (0 turns the details off; r-bounded-everything).
CI_DETAIL_LINES_RANGE = (0, 10_000)
CI_DETAIL_CHARS_RANGE = (0, 100_000)
CI_DETAIL_TESTS_RANGE = (0, 1_000)
CI_DETAILS_MARKER_RANGE = (0, 50_000_000)
#: The bounds of the caps on the failure tails and failed ids a gate keeps (`max_failed_tests`,
#: `max_tails`, `tail_lines`, `line_chars`).
CI_MAX_FAILED_RANGE = (1, 100_000)
CI_MAX_TAILS_RANGE = (0, 10_000)
CI_TAIL_LINES_RANGE = (1, 10_000)
CI_LINE_CHARS_RANGE = (1, 100_000)
#: The most places `[ci].failed_before` may ask for.
CI_FAILED_BEFORE_RANGE = (0, 10_000)
#: `[ci].keep_log`'s values.
CI_KEEP_LOG_MODES = ("off", "failed", "always")


def _one_in(v: object) -> str:
    """One in one would leave no place for a file that failed."""
    if v == 0 and type(v) is int:
        return ""
    return (why := int_between(2, CI_FAILED_BEFORE_RANGE[1])(v)) and f"{why}, or 0 for none"


@declare("ci")
@dataclass
class CiConfig:
    """The CI gate: the checks that must pass on the merge result before a task is done."""

    command: str = knob(
        "",
        doc="The command the `ci` gate and `ddflow ci run` execute in a scratch worktree of the branch merged with the base. Empty (default): the project's own pre-push stage, `pre-commit run --hook-stage pre-push`, run over the diff the check is about (the branch against its base, or the range a merge added) when .pre-commit-config.yaml exists; with neither, the gate is UNAVAILABLE (never a pass). Set it to run something else, e.g. `uv run ruff check . && uv run pytest -q`.",
    )
    base: str = knob(
        "",
        doc="The branch merged into the task's branch before the checks run, so an interaction with what the base has become is tested (a parallel merge's effect). Empty (default): the repository's default branch.",
    )
    ruff_autofix: bool = knob(
        True,
        doc="Whether a `ddflow ci run` auto-corrects ruff lint/format drift it finds on an item's branch before it can merge. When a `ddflow ci run` you start for an item fails on the PRE-COMMIT ruff hooks (`ruff check`, `ruff format --check`) and this is on, the run also runs `ruff check --fix` then `ruff format` over the changed Python files in the item's own worktree and names each file it changed in its output, its log and the gate evidence; the gate stays failed until the agent commits them and re-runs, so a file with drift cannot reach the merge (the recurring `git push` pre-commit failure, Bci-ruff-format-check-ci-lint-*). Ruff is run as `uv run ruff` when the project has a `uv.lock` (the pinned venv the `repo: local` hooks use), else as `ruff` when it is on PATH; with neither the correction is recorded unavailable. `ddflow gate run <id> ci` never writes in the tree it judges: it names the commands to run. false: a `ci run` only names them too.",
    )
    pins_precheck: bool = knob(
        True,
        doc="Before the default CI command runs, check the project's pinned outputs (`ddflow pins regenerate --check`, the recipes in `[pins].recipes_file`) in the merge result. A pin that was current on the branch can be stale once the base moved (README tables, snapshots); the run then ends at once as failed, naming the stale pins and the fix (`ddflow pins regenerate`), instead of running the whole suite to a failure that does not say so. A pin that cannot be checked is skipped, never a failure. false: go straight to the command. A custom `--command` is never prechecked.",
    )
    timeout_s: int = knob(
        3600,
        doc="Seconds the CI command may run before the gate records UNAVAILABLE. Default 3600: sized for the whole test suite (`ci run --full`, the merge queue's batch); an item's selected run is far shorter.",
    )
    keep_log: str = knob(
        "failed",
        doc="Whether a ci run keeps the COMPLETE output of its command in a durable log (B70792e9e7e): failed (default: a run that did not pass) | always | off. Without it only the last `tail_chars` characters survive, so the step of a multi-step command that failed first, before more output followed it, left no trace and the scratch tree it ran in was already deleted. The log is `.ddflow/runs/<item>/ci-output-<time>-<pid>.log` (`_ci` for a run with no item; `ci-merge-output-...` for the after-merge check; the merge queue keeps its own per entry), machine-local and never committed, written by the same writer as the gate run logs (so only the newest 10 per item and kind are kept), redacted like the other logs and bounded by `log_max_bytes`. Its path is in the failure message, the result (`output_log`), the `ci.result` event of the after-merge check and the ci gate's evidence note; `ddflow ci log` (MCP: `ddflow_ci` action `log`) lists the newest. Change it for the project (`ddflow config --set ci.keep_log always`), for this machine (add --local), per run (DDFLOW_CI_KEEP_LOG) or over MCP with `ddflow_configure`.",
        choices=CI_KEEP_LOG_MODES,
        strictest=("always", "every ci run keeps its whole output"),
    )
    log_max_bytes: int = knob(
        5_000_000,
        doc="The most bytes one ci output log keeps (`keep_log`), from 1000 to 100000000. A longer output keeps its first and its last half with a line between them saying how many bytes were left out: the failing step is at either end far more often than in the middle. The text is redacted before it is cut.",
        check=int_between(*CI_LOG_BYTES_RANGE),
    )
    tail_chars: int = knob(
        4000,
        doc="How many characters of the END of a ci run's output are printed after a failure and recorded as its `output_tail`, and how many of a command gate's output characters its evidence keeps as `tail` (default 4000, from 100 to 200000; output_evidence without a config keeps its legacy 2000-character default). The whole output is in the `keep_log` file.",
        check=int_between(*CI_TAIL_CHARS_RANGE),
    )
    detail_lines: int = knob(
        100,
        doc="The most message lines of one failing test's failure section a gate keeps as `failed_details` (default 100, from 0 to 10000; 0 keeps none). A longer section is not kept at all, since a partial offender list would read as fewer offenders. They stand in for a failure reason pytest CUT, so the baseline-red comparison can still tell an improvement from a new offender (B17ded97c5f).",
        check=int_between(*CI_DETAIL_LINES_RANGE),
    )
    detail_chars: int = knob(
        300,
        doc="The longest single line of a failure section a gate keeps as `failed_details` (default 300, from 0 to 100000): a section holding a longer line is not kept. See `detail_lines`.",
        check=int_between(*CI_DETAIL_CHARS_RANGE),
    )
    detail_tests: int = knob(
        10,
        doc="How many failing tests of one run keep `failed_details` (default 10, from 0 to 1000; 0 keeps none). See `detail_lines`.",
        check=int_between(*CI_DETAIL_TESTS_RANGE),
    )
    details_max_chars: int = knob(
        200_000,
        doc="The most characters of the `ddflow-ci-details` line a `ddflow ci run` prints for the gate that records its output (default 200000, from 0 to 50000000; 0 prints none). Past it the gate keeps the cut reasons, which compare conservatively (B3747ef9738).",
        check=int_between(*CI_DETAILS_MARKER_RANGE),
    )
    max_failed_tests: int = knob(
        50,
        doc="How many failing test ids (FAILED and ERROR each) a gate lists in its evidence (default 50, from 1 to 100000); the rest are counted as `failed_tests_more`. The whole list of a run is in the gate's blob.",
        check=int_between(*CI_MAX_FAILED_RANGE),
    )
    max_tails: int = knob(
        10,
        doc="How many failure sections' tails a gate keeps as `failure_tails` (default 10, from 0 to 10000).",
        check=int_between(*CI_MAX_TAILS_RANGE),
    )
    tail_lines: int = knob(
        12,
        doc="How many of the last lines of each failure section are kept in its `failure_tails` entry (default 12, from 1 to 10000).",
        check=int_between(*CI_TAIL_LINES_RANGE),
    )
    line_chars: int = knob(
        240,
        doc="How many characters of each failure-tail line are kept (default 240, from 1 to 100000), and so of an ERROR reason recovered from a tail's last line. A reason the summary line gives (FAILED or ERROR) is kept whole.",
        check=int_between(*CI_LINE_CHARS_RANGE),
    )
    workers: str = knob(
        "auto",
        doc="The pytest-xdist worker count that replaces `{workers}` in the gate commands and in `ddflow tests` output: `auto` (default) computes it when the tests run, clamp(floor(cores * [schedule.signals.load_per_core].high - current load average), min_workers, max_workers), halved above the memory_pressure high mark, minimum at its critical mark, and never above the number of test files the command names; a number fixes it. The inputs are logged in the gate evidence (D-agent-test-etiquette).",
    )
    min_workers: int = knob(
        1,
        doc="The fewest workers `[ci].workers = auto` may compute, at least 1.",
    )
    suite_min_workers: int = knob(
        8,
        doc="The fewest workers a run that holds the host-wide full-suite lock gets, however loaded the host (capped by max_workers; critical memory pressure still wins). The lock serialises every agent's full suite, so a holder cut to `-n 1` by the load clamp kept the rest waiting for hours. 1 turns the floor off.",
    )
    max_workers: int = knob(
        48,
        doc="The most workers `[ci].workers = auto` may compute, however idle the host.",
    )
    max_concurrent_suites: int = knob(
        1,
        doc="How many full test suites (the CI-parity run of `ddflow ci run --full`, the merge queue, the after-merge check and the `unit_tests` gate when its command names no test file) may run at once on this host, counted across every project and agent of the user through a lock in the user's state directory. A run over the limit waits `suite_wait_s`, then is UNAVAILABLE ('blocked on <holder> since <time>'), never a pass. A selected run queues only when it is heavy: see `selected_lock_s`.",
    )
    selected_lock_tests: int = knob(
        20,
        doc="A SELECTED `ddflow ci run` (tests_scope = selected) that reaches more test files than this queues for the host-wide full-suite slot like the whole suite does, when too few measured runs exist for `selected_lock_s` to decide. The always-run guards are not counted: every item runs them, so they say nothing of the change. Default 20; 0: a selected run never queues, whatever is measured. Either way its pytest workers are the computed count (`[ci].workers`, at most `max_workers`, never above the files), not one per core (B1401457afd).",
    )
    selected_lock_s: int = knob(
        600,
        doc="A SELECTED `ddflow ci run` predicted to run longer than this many seconds queues for the host-wide full-suite slot. The prediction is the median worker-seconds per selected test file of past `ci` gates (their run time without the queue wait and the always-run guards), times the selected files, over the workers `[ci].workers` computes now: a loaded host grants fewer workers, so the same selection predicts longer. Default 600. The gate evidence records the decision as `admission`: `basis` is `measured` only when past runs gave the prediction, else `file_count`. 0: only `selected_lock_tests` decides.",
    )
    selected_lock_min_runs: int = knob(
        5,
        doc="The fewest measured `ci` runs `selected_lock_s` needs; with fewer, `selected_lock_tests` decides. A run measures only when it ended in a verdict, its selected tests ran, and it recorded its seconds and worker count. At least 1.",
    )
    selected_lock_runs: int = knob(
        50,
        doc="How many of the newest measured `ci` runs the prediction of `selected_lock_s` takes its median from, which also bounds the search of the log. At least 1.",
    )
    suite_wait_s: int = knob(
        1800,
        doc="Seconds a full-suite run waits for a free slot (`max_concurrent_suites`) before it reports who holds it.",
    )
    suite_queue_stale_s: int = knob(
        120,
        doc="Seconds a run queued for the full-suite lock may go without a heartbeat before the queue passes over it (a stopped process). A waiter killed outright leaves the queue within about a second. Waiters are served first in, first out.",
    )
    suite_queue_grace_s: int = knob(
        120,
        doc="Seconds a run that gave up waiting for the full-suite lock keeps its place in the queue, so a retry within it is not sent to the back.",
    )
    progress_s: float = knob(
        30.0,
        doc="Seconds between the progress lines `ddflow gate run ci` prints to stderr while it queues for the full-suite lock or tests (queued or testing, suites running, time elapsed). 0 keeps the gate silent.",
        check=float_between(0.0, 86400.0),
    )
    keep_env: list[str] = knob(
        factory=list,
        doc="Variables the CI command keeps although `[gates].scrub_env` removes them from a gate's or the CI command's environment (the caller's identity variables). Empty by default; `[gates].keep_env` applies to every gate command as well.",
    )
    #: Health of the base after a merge lands: off | fast (lint, format, security: the
    #: pre-commit set without the test hooks) | full (the whole command).
    on_merge: str = knob(
        "fast",
        doc="Health check of the base right after a merge lands: off | fast (default: the project's pre-commit set without the test hooks, `SKIP=tests,scenarios`; an explicit [ci].command runs as written) | full (the whole command). The result is recorded as `ci.result`; each failing check files one bug and fix task while the bug is open. A project with no CI command is left alone.",
        choices=CI_ON_MERGE_MODES,
        strictest=("full", "the whole CI command runs after a merge"),
    )
    tests_scope: str = knob(
        "selected",
        doc="Which tests `ddflow ci run` runs for ONE item (D-test-economy-r2), selected | full. selected (default) runs every non-test pre-push hook plus only the tests the change reaches (`ddflow tests --item`), records the scope, the selected count and the cut set in the gate evidence, and runs the whole suite instead when the selector says so (a hub, conftest, pyproject, the pre-commit config, an unknown file type, or no test reaches the change); full runs the whole suite. `ddflow ci run --full`, and the merge queue integrator (one run per batch) always run the whole suite; a ref that is no item (a bare sha) takes the same selection. Applies to the default pre-push command only: an explicit [ci].command runs as written.",
        choices=CI_TESTS_SCOPES,
        strictest=("full", "every item's ci run takes the whole suite"),
    )
    wide_change_paths: list[str] = knob(
        factory=list,
        doc="Globs of the files so widely used that a change to one needs one WHOLE-suite run before it merges (entry points such as setup or upgrade, the shared conftest.py): `ddflow merge` refuses the item until its ci gate passed on the whole suite (`ddflow gate run <id> ci --full`); every other ci run keeps its selection. It supersedes the deferral of D-deferred-full-suite-2026-12-01 for these changes only. Empty (default): no file is wide.",
    )
    wide_change_cut: int = knob(
        0,
        doc="The other measure of a wide change (see `wide_change_paths`): a change that leaves this many or more reached test files past the budget (`[gates].unit_tests_max_files`), or that reaches every test (a hub), needs that whole-suite run before it merges. 0 (default): not measured. A small value makes many merges slower and the machine busier.",
        check=int_between(0, 1_000_000),
    )
    suite_scope: str = knob(
        "auto",
        doc="How each ci / unit_tests suite is contained on this host (DX-ci-suite-cgroup-scope): auto | off | required. auto runs each suite in a transient systemd USER scope when `systemd-run` is on PATH and the user bus (`$XDG_RUNTIME_DIR`) is present -- a cgroup with a hard wall-clock cap (`RuntimeMaxSec` = the run's budget) and kill-on-owner-exit (`KillMode=control-group`, `systemctl --user stop`), which reaches children that left the process group -- and otherwise runs under the process-group watcher alone. required refuses the run (never runs uncontained) rather than fall back. off is the watcher alone. The scope's unit name is recorded in the gate evidence (`suite_scope`: mode, scope); `ddflow doctor` names a scope that outlived its run. Never kills a live owner's suite: the scope's RuntimeMax is the run's own budget, and a stop is only issued by the run that owns it.",
        choices=CI_SUITE_SCOPES,
        strictest=(
            "auto",
            "systemd scope when available, never an unavailable run for its absence",
        ),
    )
    suite_scope_gates: list[str] = knob(
        factory=lambda: ["unit_tests", "ci", "regression_check"],
        doc="The command gates whose run is contained like a `ddflow ci run` suite (`suite_scope`): each takes a transient systemd user scope that is stopped when the run ends, so a child that left the process group (`setsid`, a forkserver worker) does not outlive it (Bgate-suite-no-scope). Default `unit_tests`, `ci` and `regression_check`; add the id of a project's own gate that runs its test suite (`ddflow config ci.suite_scope_gates ...`, `--local`, `DDFLOW_CI_SUITE_SCOPE_GATES`, or `ddflow_configure`). A gate whose command is a no-op or itself `ddflow ci run` is never wrapped; with `suite_scope = required` a listed gate is refused (unavailable) when no scope can be made. Empty: no command gate is scoped.",
    )
    full_suite_interval_s: int = knob(
        14400,
        doc="Seconds between deferred whole-suite runs (default 14400; 0 = off: nothing is deferred). Where an item's ci / unit_tests would take the whole suite, the project's test command runs through the `[test_runner]` adapter only as a deferred batch: one run at the first idle moment once this long has passed since the last, for every merge awaiting it. Per stack: any runner `[test_runner]` reads.",
        check=int_between(0, 31536000),
    )
    full_suite_max_wait_s: int = knob(
        86400,
        doc="The longest a merge waits for its deferred whole-suite run (default 86400; 0 = no limit): the oldest request this old forces a run even when the suite slot is busy or one ran a moment ago.",
        check=int_between(0, 31536000),
    )
    full_suite_backoff_s: int = knob(
        0,
        doc="Seconds a deferred whole-suite run waits after a run that ended without settling every merge it covered (failed with no culprit found, or unavailable), counted from that run's end (default 0 = a quarter of `full_suite_interval_s`). The max wait does not override it: an overdue request never starts the next whole suite back to back.",
        check=int_between(0, 31536000),
    )
    full_suite_probe_max: int = knob(
        40,
        doc="At most this many test runs a failed deferred run may spend on finding the merge each failing test starts to fail at, on commits of main (default 40; about 7 runs place a failure among 120 merges, and 3 more confirm it; 0 = no search: every covered merge stays awaiting and is named a suspect). A runner that cannot narrow by test id never searches.",
        check=int_between(0, 10000),
    )
    full_suite_flaky_max: int = knob(
        5,
        doc="How many flaky tests a deferred whole-suite run may have and still settle the merges it covered (default 5; 0 = none: one flaky test leaves every merge waiting). A failing test of the run is run again at the same commit: one that then passes twice alone is flaky, named in the record and filed as a bug of its own; one that fails again is a real failure and keeps main red. More flaky tests than this settle nothing. A merge that added or changed one of the flaky tests keeps waiting whatever the number. It decides what counts as green, so an agent needs a person's approval to change it.",
        check=int_between(0, 1000),
    )
    full_suite_bug_max: int = knob(
        5,
        doc="At most this many bugs one failed deferred whole-suite run files (default 5), one per failing test file; the failures of the files left out are named in the first bug.",
        check=int_between(1, 1000),
    )
    covering_run_max: int = knob(
        20,
        doc="How many recorded whole-suite `unit_tests` runs of OTHER items `ddflow gate run <merged item> unit_tests` examines (newest first) for one that settles the merged item without another suite (default 20, at most 500; 0 = never: every merged item runs its own). A run covers a merged item when ddflow can verify it from the log and git, never on an agent's word: its outcome is passed, `gate run` measured it (the command digest is recorded and equals this gate's command), it took the whole suite (`scope` full), exited 0, printed a pytest summary with passes and no failure, ran on a clean tree, and the item's merged commit is an ancestor of that tree's commit. The pass is recorded with scope `covered` and names the run (`covered_by`, `covering_item`, `covering_tree_sha`, `covering_output_digest`, `merged_sha`). A run that fails any check covers nothing and the gate runs as before.",
        check=int_between(0, 500),
    )
    guard_budget_s: int = knob(
        1200,
        doc="The guard tier's budget in SERIAL test seconds as the durations store measured them (`.ddflow/local/durations.json`; default 1200, about 75 s of wall clock at 48 workers; 0 = no automatic joiners and no cap). The tier is every test file a selected `ddflow ci run` takes for EVERY item: the declared guards (`always_tests`, `ALWAYS = True`) plus the cheap contract tests that join by themselves: a module that reads a generated or shared file (the README, docs, templates, goldens, fixtures) with every test at most `guard_test_max_s`, cheapest first, until this budget is used. A declared module costing more than the whole budget alone is left out with the message. `ddflow ci run --list-guards` prints the tier, what it cost and what was left out; tests/test_guard_tier.py fails when the declared tier alone outgrows the budget and names what to move to the slow tier. Change it for the project (`ddflow config ci.guard_budget_s 600`), for this machine (add --local), per run (DDFLOW_CI_GUARD_BUDGET_S), or over MCP with `ddflow_configure`.",
        check=int_between(0, 100000),
    )
    guard_throttled_from: float = knob(
        0.005,
        doc="From which throttled share on (0 to 1; default 0.005) a run's times do not count toward `guard_budget_s`: the share of the run in which the processes together had used up the CPU quota of their cgroup. Such a run takes several times as long and says nothing about what a test costs. A guard is judged by its unthrottled samples; one that has none keeps the throttled ones, and `ddflow ci run --list-guards` counts what was left out. 0 = every run counts. On a host without a CPU quota nothing is throttled. A higher value lets slower runs in; only a person may change it (`ddflow config ci.guard_throttled_from 0.02`; add --local for this machine), an agent asks with --approval request.",
        check=float_between(0, 1),
    )
    guard_test_max_s: float = knob(
        1.0,
        doc="The longest ONE test may take (seconds, newest measured run; default 1.0) for its module to join the guard tier by itself (see `guard_budget_s`). A module with a test over it stays out and `ddflow ci run --list-guards` says it belongs to the slow tier; a module no run has measured never joins (a missing time is not a zero). Declared guards are not held to it.",
        check=float_between(0.01, 3600.0),
    )
    always_tests: list[str] = knob(
        factory=lambda: [
            "tests/test_constants_ratchet.py",
            "tests/test_layering*.py",
            "tests/golden/**",
            "tests/test_uc_surf_setup_ops_transcript.py",
            "tests/test_uc_surf_loop_transcript.py",
            "tests/test_readme_*.py",
            "tests/test_mcp_tool_budget.py",
            "tests/test_mcp_parity.py",
        ],
        doc="Test-file globs a selected `ddflow ci run` (see `tests_scope`) runs for EVERY item in addition to the tests its change reaches, plus any test file declaring `ALWAYS = True` at module level. They are the repo-wide guards and pins (the constants ratchet, the layering guard, golden snapshots, the setup-ops and loop transcripts, the README table pins, the tool budget, CLI/MCP parity: the ones that have broken main past a selection; measured about 30 s plus the loop transcript's one long test). Left out of the default for their cost, add them when they bite: `tests/test_architecture_guards.py` (18 s), `tests/test_compat*.py`, `tests/test_uc_surf_registry_rule_transcript.py` (37 s): their input is the whole code base, so no import closure can know a change affects them. Recorded in the gate evidence as `always` (count, files) and `always_s` (the seconds they cost); an empty closure still runs the whole suite (which holds them). Empty list: only the selection (and any `ALWAYS = True` file) runs.",
    )
    failed_before: int = knob(
        20,
        doc="How many test files a selected `ddflow ci run` of an ordinary change (no hub module, no test infrastructure) takes beside the tests the change reaches: those that failed for the most items before, whatever the items changed (default 20; 0 = none). They catch what breaks far from the change. They come ON TOP of `[gates].unit_tests_max_files`; the run's record and `ddflow tests` say how many files are above it.",
        check=int_between(*CI_FAILED_BEFORE_RANGE),
    )
    failed_before_new: int = knob(
        5,
        doc="One in this many of the places `failed_before` fills, and of those a hub change fills, goes to a test file added lately, which had no time to fail (default 5; 0 = none).",
        check=_one_in,
    )
    failed_before_keep: int = knob(
        50,
        doc="A change that reaches more files than `[gates].unit_tests_max_files` runs this percentage of that bound, the nearest first, beside the `failed_before` files (default 50; 100 = all of it). Tests it changes or that declare `GOVERNS` always run.",
        check=int_between(0, 100),
    )
    preflight: list[str] = knob(
        factory=list,
        doc="Globs of the cheap test files a `ddflow ci run` runs FIRST, on the merged tree: the static rules (a file size, a layout, a list that must be complete) that would otherwise fail a run after its selected tests. The run stops there and is failed only when a test fails that the base is shown to pass, or to fail with another text. Any other failure, and a check that gave no answer, is named and stops nothing. Files that passed are not run again by the later stages of a selected run. They are narrowed through the project's test runner, as `tree_guards` are. Empty list (default): no first checks.",
    )
    tree_guards: list[str] = knob(
        factory=lambda: ["auto"],
        doc="Globs of the test files whose input is the WHOLE tree: no import closure selects them and they are held to neither `guard_test_max_s` nor `guard_budget_s`. Every selected `ddflow ci run` runs them on the merged tree (the base plus the branch) as a stage of their own, and `[merge].tree_guards` runs them before a landing. They are narrowed through the project's test runner; a stack whose runner cannot be narrowed to files leaves this empty and names its guards in `tree_guards_command`. A check that cannot run makes the run unavailable, never passed. The ci gate evidence counts them as `tree_guards` (files, tests) and `ddflow ci run --list-guards` prints the set. `auto` (default) is the set ddflow ships for a Python project (architecture, file size, module splits, descriptor parity, ...; a name that matches no file adds nothing); add globs beside it, or leave it out to replace it. Empty list: no guard tests.",
    )
    tree_guards_command: str = knob(
        "auto",
        doc="One command run on the whole merged tree beside the `tree_guards` tests, as written (e.g. `go vet ./... && go test ./internal/arch`). auto (default): the project's own lint and format hooks (pre-commit ids ruff, ruff-check, ruff-format that run at pre-push) over every file, so the version the project pins decides; nothing in a project without them. Its failure is not a test failure and is never accepted as baseline-red. Empty: no command.",
    )
