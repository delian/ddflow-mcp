"""The tree-guards tier: the checks whose input is the WHOLE tree (MR-tree-guards-tier).

A guard that scans the repository (a size cap, a layering rule, a descriptor table) imports
nothing a change touches, so import-closure selection never picks it, and it is too slow for the
per-test cap of the guard tier (`ci.guards`). Such a guard is declared as data instead and runs on
the merged tree (the base plus the branch) in every selected ci and before a merge lands:

* `[ci].tree_guards`: globs of test files, narrowed through the project's own test runner;
* `[ci].tree_guards_command`: one command run as written, the whole of it for a stack whose runner
  cannot be narrowed to files. ``auto`` is the project's own lint and format hooks over every file.

`checks` is the one list both callers run, each entry a stage with its own outcome: a further
whole-tree check (the suite-backed pins) is one more entry. An entry that cannot be built carries
``problem`` and its outcome is unavailable. Nothing here starts a process.
"""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass
from pathlib import Path

from ...adapters import git as G
from ...config import Config
from ...core.digest import content_digest
from ...core.globs import match as globs_match
from .. import testrunner as TRN
from ..testrunner.shell import single_invocation
from ..testselect import is_test_file, run_command
from .precommit import PRE_COMMIT_CONFIG, pre_push_hook_ids

#: The stage ids (`ci_scope` evidence ``ran``) of the two checks.
COMMAND = "tree-command"
TESTS = "tree-tests"
#: In `[ci].tree_guards`: the `SHIPPED` set. As `[ci].tree_guards_command`: the project's own lint
#: and format hooks.
AUTO = "auto"
#: What ``auto`` names: the whole-tree guards of a Python project laid out like ddflow's.
SHIPPED = (
    "tests/test_arch_*.py",
    "tests/test_architecture_guards.py",
    "tests/test_config_layout.py",
    "tests/test_event_upcasters.py",
    "tests/test_evidence_reader_parity.py",
    "tests/test_file_size_ratchet.py",
    "tests/test_module_splits.py",
    "tests/test_no_agent_literals.py",
    "tests/test_numeric_knob_ratchet.py",
    "tests/test_parity_gate.py",
    "tests/test_ports_contract.py",
    "tests/test_ratchet_no_dead_knobs.py",
    "tests/test_repo_is_generic.py",
)
#: The pre-commit hook ids ``auto`` takes. A project without one of them gets no lint from it.
LINT_HOOKS = ("ruff", "ruff-check", "ruff-format")


@dataclass(frozen=True)
class Check:
    """One stage of the tier. ``command`` runs it; ``problem`` says why it cannot be run, which is
    an unavailable outcome and never a skipped one."""

    id: str
    name: str
    command: str = ""
    files: tuple[str, ...] = ()
    problem: str = ""
    #: Whether a failure is a list of failing tests (what the base can be compared on).
    tests: bool = False
    #: Whether the project's whole suite, hooks included, runs it already.
    held: bool = False
    #: The setting the command comes from, named when it cannot run.
    source: str = "the pre-commit `tests` hook"


def _globs(cfg: Config) -> list[str]:
    """`[ci].tree_guards` with ``auto`` spelt out."""
    said = cfg.ci.tree_guards
    return [*(SHIPPED if AUTO in said else ()), *(g for g in said if g != AUTO)]


def _matching(
    cfg: Config, tree: Path, globs: list[str] | None = None
) -> dict[str, list[str]] | None:
    """glob -> the test files of ``tree`` it names (``globs``: `[ci].tree_guards`); None when git
    could not list the tree, which is not a tree without guards."""
    globs = _globs(cfg) if globs is None else globs
    if not globs:
        return {}
    tracked = G.paths(tree, "ls-files")
    if tracked is None:
        return None
    tests = sorted(p for p in tracked if is_test_file(p))
    return {g: [p for p in tests if globs_match(p, g)] for g in globs}


def files(cfg: Config, tree: Path) -> list[str]:
    """The test files of ``tree`` that `[ci].tree_guards` names."""
    return _named(_matching(cfg, tree) or {})


def _named(found: dict[str, list[str]]) -> list[str]:
    return sorted({p for tests in found.values() for p in tests})


def unmatched(cfg: Config, tree: Path) -> list[str]:
    """The globs the project wrote that name no test file of ``tree`` (a guard renamed or never
    there); a name of the shipped set is no claim that the project has it."""
    found = _matching(cfg, tree) or {}
    return [g for g in cfg.ci.tree_guards if g != AUTO and g in found and not found[g]]


def command_of(cfg: Config, tree: Path) -> str:
    """`[ci].tree_guards_command` as it runs in ``tree`` ("" for none)."""
    said = cfg.ci.tree_guards_command.strip()
    if said != AUTO:
        return said
    hooks = [h for h in pre_push_hook_ids(tree) if h in LINT_HOOKS]
    # SKIP emptied: pre-commit exits 0 for a hook the caller's environment skips
    runs = (f"SKIP= pre-commit run {h} --hook-stage pre-push --all-files" for h in hooks)
    return " && ".join(runs)


def declared(cfg: Config, paths: list[str]) -> bool:
    """Whether a tree of ``paths`` can have a check at all, without making that tree."""
    command = cfg.ci.tree_guards_command.strip()
    if command and (command != AUTO or PRE_COMMIT_CONFIG in paths):
        return True
    return any(is_test_file(p) and globs_match(p, g) for p in paths for g in _globs(cfg))


def checks(cfg: Config, tree: Path, suite: str) -> list[Check]:
    """The checks of the tier on ``tree``, [] when it declares none. ``suite`` is the project's
    test command the guard files are narrowed from ("" for none)."""
    command = command_of(cfg, tree)
    found = [_command_check(cfg, command)] if command else []
    if tests := _tests_check(cfg, tree, suite):
        found.append(tests)
    return found


def _command_check(cfg: Config, command: str) -> Check:
    lint = cfg.ci.tree_guards_command.strip() == AUTO  # the suite's own hooks run these
    source = "[ci].tree_guards_command"
    return Check(COMMAND, "tree-guard command", command, held=lint, source=source)


def _tests_check(cfg: Config, tree: Path, suite: str) -> Check | None:
    return tests_check(cfg, tree, suite, _globs(cfg))


def tests_check(
    cfg: Config,
    tree: Path,
    suite: str,
    globs: list[str],
    *,
    stage: str = TESTS,
    label: str = "tree-guard tests",
    setting: str = "[ci].tree_guards",
) -> Check | None:
    """The stage that runs the test files of ``tree`` that ``globs`` name, the value of
    ``setting``; None when they name none."""
    found = _matching(cfg, tree, globs)
    if found is None:
        why = "git could not list the files of the tree, so its guards are unknown"
        return Check(stage, label, problem=why, tests=True)
    guards = _named(found)
    if not guards:
        return None
    narrowed = run_command(suite, guards, tree, cfg) if suite else ""
    why = (
        f"the project's test command cannot be narrowed to {', '.join(guards[:3])}: run these "
        f"guards from [ci].tree_guards_command and take them out of {setting}"
    )
    name = f"{label} ({len(guards)} files)"
    command, problem = _runs_every_guard(cfg, narrowed, tree) if narrowed else ("", why)
    # never held by a whole suite: its selection, fail-fast and test paths decide what it really
    # ran, and its command line cannot prove one guard did, so the guards run as their own stage
    return Check(stage, name, command, tuple(guards), problem, tests=True)


#: Options by which a test command runs no test at all.
NO_RUN = ("--collect-only", "--co")


def every_test(cfg: Config, command: str, tree: Path) -> tuple[str, str]:
    """`_runs_every_guard` for a caller with a test command of its own (the base's comparison)."""
    return _runs_every_guard(cfg, command, tree)


def _runs_every_guard(cfg: Config, command: str, tree: Path) -> tuple[str, str]:
    """``(command, problem)``: ``command`` made to run every guard it names. A fail-fast is lifted
    through the runner (a guard red on main would hide the rest); one it cannot lift, or a command
    that only collects, is a problem."""
    if any(w in NO_RUN for w in single_invocation(command) or []):
        return "", "the project's test command only collects (--collect-only): no guard would run"
    runner = TRN.reader_for(command, cfg, tree)
    if runner.stops_early(command):
        lifted = runner.lift_fail_fast(command, {})
        if lifted is None:
            return "", "the project's test command stops at its first failure, not liftable"
        command = lifted[0]
    return _unselected(runner, command), ""


def _unselected(runner, command: str) -> str:
    """``command`` with the suite's own selection off (`TestRunner.unfiltered`): a guard named
    explicitly must run. pytest's keyword and deselected ids go too, beside its markers."""
    command = runner.unfiltered(command)
    if runner.name != "pytest":
        return command
    words = shlex.split(command)
    kept = [w for i, w in enumerate(words) if not _deselecting(words, i)]
    return f"{shlex.join(kept)} -k ''"


def _deselecting(words: list[str], i: int) -> bool:
    word = words[i]
    return word.startswith("--deselect") or (i > 0 and words[i - 1] == "--deselect")


def digest(checks: list[Check]) -> str:
    """What identifies a set of checks: a recorded pass stands for exactly the commands and the
    files it ran, not for as many others."""
    return content_digest(json.dumps([(c.id, c.command, c.files) for c in checks]))


def counted(check: Check, output: str, cfg: Config, tree: Path) -> tuple[int | None, str]:
    """``(tests that ran, why a clean exit is still no verdict)``: None when the runner reports no
    count, and a run that executed no test verified nothing."""
    if not check.tests:
        return None, ""
    runner = TRN.reader_for(check.command, cfg, tree)
    if runner.ran_nothing(output):
        return 0, f"{check.name}: no test ran, so nothing was checked"
    counts = runner.counts(output)
    ran = sum(counts.get(k, 0) for k in ("passed", "failed", "error", "xfailed", "xpassed"))
    if counts and not ran:  # a summary that counts only what did not run (skipped, collected)
        return 0, f"{check.name}: no test ran, so nothing was checked"
    return (ran if counts else None), ""


def summary(cfg: Config, tree: Path) -> dict:
    """The tier of ``tree`` from ONE listing: its guard files, its command, the globs the project
    wrote that match nothing, and whether git could list the tree at all (``unknown``)."""
    found = _matching(cfg, tree)
    gone = [g for g in cfg.ci.tree_guards if g != AUTO and found and g in found and not found[g]]
    return {
        "files": _named(found or {}),
        "command": command_of(cfg, tree),
        "unmatched": gone,
        "unknown": found is None,
    }


def listing(cfg: Config, tree: Path, said: dict | None = None) -> list[str]:
    """The tier's lines of `ddflow ci run --list-guards` (from ``said``, a `summary`)."""
    said = said if said is not None else summary(cfg, tree)
    command = [f"  command: {said['command']}"] if said["command"] else []
    if said["unknown"]:
        return ["tree guards: unknown, git could not list the files of this tree", *command]
    head = (
        f"tree guards: {len(said['files'])} test file(s) on the merged tree, in every selected ci"
    )
    gone = [f"  matches no file: {g}" for g in said["unmatched"]]
    return [head, *(f"  {p}" for p in said["files"]), *command, *gone]
