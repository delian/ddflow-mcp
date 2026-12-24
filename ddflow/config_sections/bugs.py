"""The `[bugs]` section: its dataclass, the values it accepts and its knob docs.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, knob
from .ids import id_problem

_MIN_BUNDLE = 1024  #: a smaller cap would leave no room for the skeleton


@declare("bugs")
@dataclass
class BugsConfig:
    """What recording a bug does to the queue, `[bugs]`."""

    #: `bug found` files the fix task (`fix-<bug>`) in the queue, so the bug is an item in
    #: the DAG: offered first (`[schedule] bugs_first`), holding its files against features,
    #: closed by the task's completion with a regression test. `bug found --no-task` for a
    #: bug fixed in the commit that found it.
    file_task: bool = knob(
        True,
        doc="Whether `bug found` files the bug's fix task in the queue (default true): `fix-<bug id>`, tagged as a bug fix, under the found item's own OPEN phase (Be8ca1270a5) instead of the standing `[bugs] phase`, carrying the bug's own found scope (the files its summary names plus the tests pinning them) unless `--globs` says otherwise -- and the item's inherited globs when the bug names more than `named_scope_at` files -- and linked to the bug. `bugs_first` offers it before features and a feature on the same files waits behind it, so bugs do not pile up under new work. `complete <fix task>` refuses while the bug is open and `--regression-test` closes it; `bug found --no-task` files no task (a bug fixed in the same commit); `bug file-tasks <id>` files the task of one open bug that has none (`--all`: every such bug; with neither it only previews). When the item named is itself an OPEN bug-fix task that fixes no other bug, that task is the fix and nothing new is filed. `false`: bugs are flat records, as before.",
    )
    #: The standing phase every fix task goes under when the found item has none of its own
    #: (`_file_fix_task` prefers the item's OPEN phase; Be8ca1270a5). Created on first use.
    phase: str = knob(
        "bugs",
        doc="The standing phase (default `bugs`) every fix task is filed under when the found item has no open phase of its own. Made on first use, with the title `Bugs`.",
        check=id_problem,
    )

    lint_checks: list[str] = knob(
        factory=lambda: ["ruff", "(CI: Lint)", "format", "bandit", "(CI: Static security scan)"],
        doc="Substrings (case-insensitive) that make a CI-filed bug one with no test to write (a lint or static-scan check): `ddflow bug fixed <Bci-...> --lint-exempt REASON` closes such a bug with the reason recorded (regression_verified=exempt-lint) instead of a `--regression-test`. A bug whose check id contains a pytest node (`::`), or matches none of these, still needs its regression test. Default: ruff, (CI: Lint), format, bandit, (CI: Static security scan).",
    )

    close_after_passes: int = knob(
        3,
        doc="How many separate deferred whole-suite runs must pass every test a bug filed by such a run names, since it last failed, before the bug is closed as `stopped_failing` (default 3): it failed at one commit, passes at another, and no fix was identified. A run that is red elsewhere counts for the files that passed in it; a skipped, deselected or uncollected test is no pass. A bug that fails again after a pass, or passes on the very commit it failed at, is marked flaky and stays open; a closed one is reopened by the next failure. 1 is refused: one pass is what a flaky test does. 0 closes none automatically (`ddflow bug stopped-failing <id>` still can, on 3 runs).",
        check=lambda v: (
            ""
            if isinstance(v, int) and not isinstance(v, bool) and (v == 0 or v > 1)
            else "must be 0 (off) or at least 2"
        ),
    )

    named_scope_at: int = knob(
        20,
        doc="How many files a bug's text may name (a `path/name.ext` token in its summary) before the fix task's default globs fall back to the inherited item globs. Up to this many named files, the task carries the bug's OWN found scope instead -- the named files that exist in the tree plus the tests pinning them (by-name, GOVERNS and data readers) -- so two narrow sibling bug fixes no longer both inherit one project-wide item glob (ddflow/**, tests/**) and exclude each other (B45b80286d2). More than this -- a bug describing a whole sweep of files -- keeps the inherited globs (the current wide default). 0 disables the found scope: the inherited globs always apply.",
        check=lambda v: "" if isinstance(v, int) and v >= 0 else "must be a non-negative integer",
    )

    #: What `bug found` collects about the machine and the tree it was found in
    #: (DX-bug-repro-bundle). Stored as an evidence blob, linked from the bug.
    repro_capture: str = knob(
        "full",
        doc="How much of a reproduction bundle `bug found` stores with the bug (default `full`): `off` stores nothing; `basic` the ddflow version, git shas, branch and tree, the agent identity and how it was derived, the DDFLOW_*/CI/gate environment variables (secrets redacted) and the config keys that differ from the defaults with the layer each came from; `full` also the item with its lease and gate records, the machine's load and free disk, the agent's recent events and, with `--test ID`, the pytest output tail. `--repro-capture` overrides it for one bug.",
        choices=("off", "basic", "full"),
        strictest=("off", "stores nothing, so nothing unredacted can be kept"),
    )
    repro_max_bytes: int = knob(
        65536,
        doc="The largest reproduction bundle stored, in bytes (default 65536). Over it, the biggest parts are cut down (output tails first) and the bundle says it was truncated.",
        check=lambda v: (
            "" if isinstance(v, int) and v >= _MIN_BUNDLE else f"must be at least {_MIN_BUNDLE}"
        ),
    )
    repro_tail_bytes: int = knob(
        4096,
        doc="How many trailing bytes of a command's or a test run's output a reproduction bundle keeps (default 4096).",
        check=lambda v: "" if isinstance(v, int) and v >= 0 else "must be a non-negative integer",
    )
    repro_events: int = knob(
        10,
        doc="How many of the filing agent's latest log events a `full` reproduction bundle lists (default 10). ddflow keeps no log of the commands an agent ran, so these stand in for the last commands (0 lists none).",
        check=lambda v: "" if isinstance(v, int) and v >= 0 else "must be a non-negative integer",
    )
    repro_test_timeout_s: int = knob(
        300,
        doc="Seconds `bug found --test ID` lets pytest run to capture its output tail (default 300); a run cut short is recorded as such.",
        check=lambda v: "" if isinstance(v, int) and v >= 1 else "must be a positive integer",
    )
    repro_runs: int = knob(
        1,
        doc="How many times `bug found --repro-cmd CMD` reruns the command at filing (default 1), and thus whether the bug's sighting was confirmed: the bundle records `reproduced yes|no`, `runs` and `failures`.",
        check=lambda v: "" if isinstance(v, int) and v >= 1 else "must be a positive integer",
    )
    repro_env: list[str] = knob(
        factory=lambda: [
            "DDFLOW_*",
            "CI",
            "CI_*",
            "GITHUB_*",
            "PYTEST_*",
            "CLAUDECODE",
            "CLAUDE_CODE_ENTRYPOINT",
            "*GATE*",
        ],
        doc="Environment variable name patterns (fnmatch) whose values a reproduction bundle records, redacted: the DDFLOW_* variables, CI markers, pytest's and the gate runner's. The Claude Code entry is the two behaviour-explaining names (which CLI and entrypoint) rather than `CLAUDE*`: the wildcard recorded the account/org UUIDs and the messaging socket path -- operator identity leaving the project without consent, and none of their names is secret-named so none was masked (B6307b787dd). A variable whose name says it holds a secret (KEY, TOKEN, SECRET, PASSWORD, ...) is recorded as set, never with its value.",
    )
    repro_redact_extra: list[str] = knob(
        factory=list,
        doc="More redaction regexes applied to a reproduction bundle, IN ADDITION to `[session] redact_patterns` and `redact_extra`.",
    )
