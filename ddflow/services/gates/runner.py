"""Running a command gate: the subprocess, its output log and summary, the exit verdict and config drift."""

from __future__ import annotations

import os
import re
import shlex
import signal
import time
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any, NamedTuple

from ...adapters.env import DEFAULT as ENV
from ...config import Config
from ...core.clock import compact_at
from ...core.records import GateOutcome
from ...infra import fsio
from ...infra import worktree as W
from .. import cmdrunner
from .. import inflight as INF
from .. import resultcache as RC
from .. import suitelock as SL
from .. import tree_bin as TB
from .. import workers as WK
from ..ci_marker import failed_checks, parse_marker, parse_run, parse_wait
from ..flakes import failed_tests, failure_evidence
from ..gateenv import child_env, env_evidence
from ..perf import testtimes
from .defs import DEFAULT_GATES, GateDef, command_provenance
from .drift import _account_for_drift
from .evidence import diff_stat, digest, tree_identity
from .suite_shape import _SHELL_OPERATORS, _runs_ddflow_ci, _runs_whole_suite
from .testcmd import suggested_test_command, summary_lines

#: Where `gate run` keeps each run's full output, under the primary's `.ddflow/`.
#: Machine-local: the directory ignores itself, so no project's .gitignore has to know.
RUNS_DIR = "runs"
#: Run logs kept per item and gate; older ones are deleted when a new one is written.
KEEP_RUN_LOGS = 10


def run_log_writer(repo: Path, item_id: str, gate: str) -> Callable[[str], str]:
    """A `keep_output` for `run_command_gate`: writes the output to
    `.ddflow/runs/<item>/<gate>-<UTC time>-<pid>.log` and returns that path relative to
    ``repo``. The newest KEEP_RUN_LOGS per item and gate are kept."""

    def keep(out: str) -> str:
        runs = fsio.ensure_ignored_dir(
            Path(repo) / ".ddflow" / RUNS_DIR,
            comment="gate run output logs: machine-local, never committed",
        )
        where = runs / item_id
        where.mkdir(exist_ok=True)
        stamp = compact_at()
        path = where / f"{gate}-{stamp}-{os.getpid()}.log"
        fsio.replace_text(path, out.encode("utf-8", "replace").decode("utf-8"), fsync=False)
        # THIS gate's logs only -- `unit-*.log` would also match gate `unit-fast`'s --
        # ordered by the stamp in the name, never by mtime (coarse on some filesystems,
        # which could rank the log just written as the oldest), and never the new one.
        mine = re.compile(rf"{re.escape(gate)}-\d{{8}}T\d{{6}}(\d{{6}})?Z-\d+\.log")
        old = sorted(
            (q for q in where.iterdir() if mine.fullmatch(q.name) and q != path),
            key=lambda q: q.name[len(gate) + 1 :],
        )
        for stale in old[: max(0, len(old) - (KEEP_RUN_LOGS - 1))]:
            stale.unlink(missing_ok=True)
        return path.relative_to(repo).as_posix()

    return keep


def _unavailable_evidence(gdef: GateDef, p: cmdrunner.CommandRun) -> dict[str, Any]:
    """The evidence of a command gate whose command did not run: why, and never a failure."""
    if p.kind == cmdrunner.MISSING:
        return {
            "reason": f"executable {p.missing!r} is not on PATH -- the gate could not run. "
            f"This is NOT a failing check; install it or reconfigure the gate.",
            "command": gdef.command,
            "missing_executable": p.missing,
        }
    if p.kind == cmdrunner.TIMEOUT:
        return {
            "reason": p.reason,
            "command": gdef.command,
            "timed_out": True,
            "elapsed_s": round(p.elapsed_s, 1),
            **_cost_evidence(p),
        }
    if p.kind == cmdrunner.NOT_FOUND:
        return {"reason": p.reason, "command": gdef.command, "exit": p.code}
    return {"reason": p.reason, "command": gdef.command}  # COULD_NOT_RUN, BUSY


def _cost_evidence(p: Any) -> dict[str, Any]:
    """cpu_user_s, cpu_sys_s, maxrss_kb, io_*_blocks and resources_source of the run, when measured
    (PM-resource-capture); a run that carries none adds nothing."""
    return p.resources.evidence() if getattr(p, "resources", None) is not None else {}


def _waited(gdef: GateDef, p: cmdrunner.CommandRun, out: str) -> float | None:
    """Seconds the run queued: the suite lock a `ci run` reported on its output, plus the
    admission slot the runner itself waited for. The slot leg is forward-looking: no production
    caller passes `slots` to the CommandRunner yet, so today only the lock wait arrives."""
    slot = p.waited_s if p.waited_s and p.waited_s > 0 else 0.0
    lock = parse_wait(out) if gdef.id == "ci" else None
    return None if lock is None and not slot else round((lock or 0.0) + slot, 6)


def _wait_evidence(
    gdef: GateDef, p: cmdrunner.CommandRun, out: str, lock_wait: float | None = None
) -> dict[str, Any]:
    """``waited_s``: the queueing the command reported or the runner did, plus the host suite
    lock this gate itself held a place for (``lock_wait``); the legs run one after the other."""
    w = _waited(gdef, p, out)
    if w is None and lock_wait is None:
        return {}
    return {"waited_s": round((w or 0.0) + (lock_wait or 0.0), 6)}


#: How much of the end of a command's output the log keeps as evidence.
OUTPUT_TAIL_CHARS = 2000


def output_evidence(text: str) -> dict[str, Any]:
    """What a gate keeps about the OUTPUT of its command: a digest of all of it (so the
    output can be checked against a kept copy), its size, the tail, and the suite's own
    verdict lines from ALL of it -- a gate that reruns its failures ends on the rerun's
    "112 passed", and the tail alone hid the first pass's "115 failed" (bug Bac392907b1).
    One builder for a command ddflow ran and for output an agent recorded
    (`record --output-file`): they used to be two copies."""
    return {
        "output_digest": digest(text),
        "output_bytes": len(text),
        "tail": text[-OUTPUT_TAIL_CHARS:],
        "summary": summary_lines(text),
        # WHICH tests failed and the end of each failure -- the summary line alone says
        # "3 failed" and nobody can tell which three (B-uc-gate-failure-evidence).
        **failure_evidence(text),
    }


def command_layer_evidence(gdef: GateDef, cwd: Path) -> dict[str, Any]:
    """Which config layer the gate's command came from, so a pass made with a command only
    this machine has is not read as the project's pass (B924bdc92d7).

    `command_layer` is "committed" or "local"; `command_digest` is a short digest of the
    command that ran; `committed_command_digest` is present when the local layer sets
    a command and the committed side has one: the committed layers' command, or the
    gate's built-in default when they define none (equal or not). Additive keys: evidence recorded without them
    reads as before. A project that cannot be located yields just the digest."""
    ev: dict[str, Any] = {"command_digest": digest(gdef.command)}
    try:
        layer, committed = command_provenance(W.repo_root(cwd), gdef.id)
    except (W.GitError, OSError):
        return ev
    ev["command_layer"] = layer
    # No committed file sets it: the built-in default is the project's command.
    committed = committed or (DEFAULT_GATES[gdef.id].command if gdef.id in DEFAULT_GATES else "")
    if layer == "local" and committed:
        # Recorded even when equal, so a local file that merely repeats the committed
        # command reads as the project's command, not as a local-only one.
        ev["committed_command_digest"] = digest(committed)
    return ev


def _run_holding_the_suite_lock(
    gdef, cwd, cfg, env, on_tick, tick_s, log_host="", fixed_env=None
):
    """(the run, the command run, its workers, seconds queued for the lock or None) of a gate's
    command. A gate that starts a whole suite holds the host-wide full-suite lock `ci run`
    takes (several agents' unit_tests gates ran suites at once: Bf37f016693) and reads its
    worker count once the slot is held, with the holder's floor. `SuiteBusy` when none frees."""
    holds = _runs_whole_suite(gdef) and not _runs_ci_with_global_options(gdef.command)
    queued_at = time.monotonic()
    who = os.environ.get("DDFLOW_AGENT") or f"{gdef.id} in {cwd}"
    ticking = on_tick is not None and tick_s > 0
    with (
        SL.hold(
            cfg,
            who,
            scope=gdef.id,
            on_tick=on_tick if ticking else None,
            tick_s=tick_s if ticking else 0,
        )
        if holds
        else nullcontext()
    ):
        lock_wait = round(time.monotonic() - queued_at, 6) if holds else None
        command, auto = WK.resolve(gdef.command, cfg, holding_suite=holds)
        timeout_s = WK.timeout_for(gdef.timeout_s, auto, cfg)
        if timeout_s > 0 and _runs_ci_with_global_options(command):
            # A `ddflow ci run` command queues for the host suite lock ITSELF (this runner
            # never takes it: `_runs_whole_suite` leaves `ci` alone, and taking it here too
            # would wait on ourselves) and budgets the run after the wait alone, printing its
            # queue time as `ddflow-suite-wait` (B4f35548c0a). The queue wait is bounded by
            # `[ci].suite_wait_s` and never comes off the run budget, so the wrapping gate
            # timeout must ADD that wait to the budget it enforces: a run that queued near
            # the gate's own limit was killed at 3600s before it started (B2efda94671), and
            # `[ci].suite_wait_s`/`DDFLOW_CI_SUITE_WAIT_S` was unreachable past that
            # (B83c7a5eb50). A `0`/negative budget stays unlimited; the wait is clamped to
            # 0 like the `SL.hold` consumer that applies it does, so a negative
            # [ci].suite_wait_s cannot SHRINK the run budget it is meant to extend.
            timeout_s += max(0, int(cfg.ci.suite_wait_s))
        command = _with_ci_caller_argv(command, log_host, fixed_env)
        p = cmdrunner.CommandRunner().run(
            cmdrunner.Declared(command, f"gates.toml [gate.{gdef.id}]"),
            cwd=cwd,
            env=env,
            timeout_s=timeout_s,
            on_tick=on_tick if ticking else None,
            tick_s=tick_s if ticking else 0,
        )
    return p, command, auto, lock_wait


def _run_evidence(
    gdef: GateDef, cwd: Path, p: Any, out: str, command: str, auto: Any, lock_wait: Any
) -> dict[str, Any]:
    """The evidence of a command that RAN: what it was, how long it took, which tree it looked at."""
    ev = {
        "command": gdef.command,
        **({"command_run": command, "workers": {"n": auto.n, **auto.inputs}} if auto else {}),
        **command_layer_evidence(gdef, cwd),
        "exit": p.code,
        "elapsed_s": round(p.elapsed_s, 1),
        **_cost_evidence(p),
        **output_evidence(out),
        # Which tests a `ddflow ci run` took (its last marker line): D-test-economy-r2.
        **({"ci_scope": sc} if gdef.id == "ci" and (sc := parse_marker(out)) else {}),
        # What that run tested and where it started (CL-run-events): its last run line.
        **({"ci_run": cr} if gdef.id == "ci" and (cr := parse_run(out)) else {}),
        # Which non-test checks the run's hook report says Failed (B2efda94671): a lint
        # failure beside red tests is a blocker, not a baseline.
        **({"checks_failed": ck} if gdef.id == "ci" and (ck := failed_checks(out)) else {}),
        # How much of elapsed_s was queueing for the host suite lock or an admission slot,
        # not running (B1d51fb9da1); absent when the run waited for nothing it can name.
        **_wait_evidence(gdef, p, out, lock_wait),
        # WHICH tree this is evidence about. Without it "the tests passed" names
        # nothing: a concurrent agent can move the tree underneath a running probe, and
        # one agent editing between two gates makes the earlier gate's evidence describe
        # source that no longer exists.
        # One identity: the commit plus the tree's exact content, so `complete` can compare
        # it with the branch that landed once the worktree is gone (`tree_identity`).
        "tree_sha": tree_identity(cwd),
        # HOW MUCH this gate was looking at. `tree_sha` answers "which tree" and is
        # opaque; this answers "how big was the change", which is what makes a recorded
        # pass auditable after the fact. A review gate that passed over 4,000 changed
        # lines in two minutes is a different claim from one that passed over 12, and
        # without this the log cannot tell them apart.
        "diff_stat": diff_stat(cwd),
    }
    return ev


def _without_ci_global_options(words: list[str]) -> list[str]:
    """The subcommand tail after the nested CLI's supported global options."""
    value_options = {"--repo", "--agent", "-a", "--reason"}
    while words and words[0].startswith("-"):
        if words[0] in ("--json", "--allow-older-version"):
            words = words[1:]
        elif words[0] in value_options and len(words) > 1:
            words = words[2:]
        elif words[0].split("=", 1)[0] in value_options:
            words = words[1:]
        else:
            break
    return words


def _runs_ci_with_global_options(command: str) -> bool:
    """Whether one compound-free command is ``ddflow [global options] ci run``."""
    if _runs_ddflow_ci(command):
        return True
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        return False
    if (
        not words
        or "\n" in command
        or any(word in _SHELL_OPERATORS or word == "|&" for word in words)
        or any("$(" in word or "`" in word for word in words)
    ):
        return False
    while words and (words[0] in ("uv", "run", "env") or "=" in words[0]):
        words = words[1:]
    if not words or words[0].rsplit("/", 1)[-1] != "ddflow":
        return False
    return _without_ci_global_options(words[1:])[:2] == ["ci", "run"]


def _with_ci_caller_argv(
    command: str, log_host: str, fixed_env: dict[str, str] | None = None
) -> str:
    """Bind only the EXECUTED nested-ci argv, preserving its configured shell text elsewhere.

    The runner's own `_runs_ddflow_ci` decides supported commands. A tokenizer locates the
    ddflow word, then its raw byte offset is found without re-serialising the command (so shell
    expansions, globs and comments stay as written). Existing ``--agent``/``-a`` stays
    authoritative; otherwise a gate-pinned ``DDFLOW_AGENT`` is made explicit so configured
    ``[agent].id`` cannot outrank it. Used after timeout/suite-lock decisions, never for the
    cache or evidence key.
    """
    caller = (fixed_env or {}).get("DDFLOW_AGENT", log_host)
    if not caller or not _runs_ci_with_global_options(command):
        return command
    try:
        words = shlex.split(command, comments=True)
        executable = next(
            i
            for i, word in enumerate(words)
            if "=" not in word and word.rsplit("/", 1)[-1] == "ddflow"
        )
    except (ValueError, StopIteration):
        return command
    options = words[executable + 1 :]
    if "--" in options:
        options = options[: options.index("--")]
    if any(w in ("--agent", "-a") or w.startswith("--agent=") for w in options):
        return command
    for found in re.finditer(r"(?<![\w.+=-])ddflow(?![\w.+=-])", command):
        at = found.end()
        opening = found.start()
        if command[at : at + 1] in ("'", '"'):
            opening = command.rfind(command[at], 0, found.start())
            if opening < 0:
                continue
            at += 1
        try:
            before = command[:opening]
            previous = len(shlex.split(before, comments=True))
            previous -= bool(before and not before[-1].isspace())
            if previous != executable:
                continue
        except ValueError:
            continue
        return command[:at] + f" --agent={shlex.quote(caller)}" + command[at:]
    return command


def run_command_gate(
    gdef: GateDef,
    cwd: Path,
    *,
    env: dict[str, str] | None = None,
    on_tick: Callable[[], None] | None = None,
    tick_s: float = 0,
    keep_output: Callable[[str], str] | None = None,
    log_host: str = "",
    cfg: Any = None,
) -> tuple[str, dict[str, Any]]:
    """Execute a command gate. Returns (outcome, evidence).

    ``keep_output`` stores the WHOLE output and returns where (`gate run` passes
    `run_log_writer`): without it the evidence holds only the tail, and its digest
    names bytes nobody kept. ``log_host`` (the running agent's id) is recorded as
    `output_log_host`: `.ddflow/runs` is git-ignored, so the log is on that agent's
    machine and a teammate's checkout has a dangling path.

    The distinction this function exists to preserve: a command that *ran and failed*
    is ``failed``; a command that *could not run* — binary missing, cwd gone, timed out —
    is ``unavailable``. Collapsing them lets a tool that quietly stopped being installed
    read as a suite that quietly started passing.
    """
    if not gdef.is_command_gate:
        reason = "no command configured for this gate"
        hint = suggested_test_command(cwd) if gdef.id == "unit_tests" else ""
        if hint:
            reason += f" -- for this project: ddflow config --set gate.unit_tests.command '{hint}'"
        return "unavailable", {"reason": reason}
    if not cwd.exists():
        return "unavailable", {"reason": f"working directory {cwd} does not exist"}

    conf = cfg if cfg is not None else Config.load(cwd)
    rc_key = RC.key(
        gdef.id, f"{gdef.command}\0timeout={gdef.timeout_s}", cwd, conf
    )  # a shorter limit may fail
    if (hit := RC.lookup(cwd, rc_key, conf)) is not None:  # same tree, command, environment
        return hit["outcome"], {
            **RC.hit_evidence(hit, rc_key or ""),
            "tree_sha": tree_identity(cwd),
        }
    who = ENV.get("DDFLOW_AGENT") or f"{gdef.id} in {cwd}"
    tree_at_request = tree_identity(cwd) if rc_key else ""  # the tree the key was made of
    with INF.enter(
        cwd, rc_key, conf, who=who, on_tick=on_tick if tick_s > 0 else None
    ) as ticket:  # a run of this key in flight is shared
        if ticket.state == "shared":
            ev = INF.shared_evidence(ticket)
            return ticket.shared["outcome"], {**ev, "tree_sha": tree_at_request}
        if ticket.state == "timeout":
            return "unavailable", {
                "reason": f"{gdef.id}: {ticket.holder_note}; not shared, not run",
                "command": gdef.command,
                "waited_s": round(ticket.waited_s, 1),
                "tree_sha": tree_at_request,
            }
        outcome, ev = _run_command_gate_uncached(
            gdef, cwd, env, on_tick, tick_s, keep_output, log_host, cfg, conf, rc_key
        )
        ticket.publish(outcome, ev)  # the waiters take it, a failure included
        return outcome, ev


def _run_command_gate_uncached(
    gdef, cwd, env, on_tick, tick_s, keep_output, log_host, cfg, conf, rc_key
):
    """The run itself (after the cache and the in-flight registry said nothing could be taken)."""
    # No bytecode cache in either direction. CPython invalidates a `.pyc` on the
    # source's mtime and SIZE -- and an agent editing in a loop produces same-second,
    # same-size edits by accident, which leaves a stale cache that looks valid. The run
    # AFTER a patch then executes the code from BEFORE it and reports a pass about
    # source that is no longer there: the worst possible failure for a verification step.
    #
    # PYTHONDONTWRITEBYTECODE alone only stops the gate WRITING a cache; it still READ
    # the one the agent's own test run left in `__pycache__`, and executed stale code
    # (tests/test_gates.py::test_a_gate_never_runs_a_stale_pyc_someone_else_wrote).
    # Pointing PYTHONPYCACHEPREFIX at an empty directory makes the interpreter look
    # there instead, so every module compiles from the source actually on disk.
    #
    # Set AFTER os.environ, so an ambient shell variable cannot quietly undo it, and
    # BEFORE the gate's own env, so an operator can still override it deliberately.
    #
    # The cost is real, and the override is the escape hatch for it: every interpreter
    # the gate starts compiles from source (measured ~0.2s -> ~1.0s for a heavy import
    # set), and a gate that INSTALLS packages (`pip install -e . && pytest`, tox) records
    # bytecode paths inside this throwaway directory in the venv's RECORD. A gate that
    # pays too much sets `env = { PYTHONPYCACHEPREFIX = "" }` -- empty disables the
    # prefix -- and accepts the stale-cache hazard for itself, knowingly.
    with fsio.scratch_dir("ddflow-pyc-", ignore_cleanup_errors=True) as no_cache:
        full_env = {
            **child_env(
                cfg if cfg is not None else Config.load(cwd)
            ),  # minus the caller's identity (`[gates].scrub_env`)
            "DDFLOW_RUNNING_GATE": gdef.id,  # a nested `ddflow ci run` leaves recording to us
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPYCACHEPREFIX": str(no_cache),
        }
        full_env.update(gdef.env)
        full_env.update(env or {})
        # A gate command that runs `ddflow ...` must get THIS tree's code, not the primary
        # checkout's on PATH: the shim only shadows the `ddflow` name, so the branch's gate
        # logic (runner, baseline, ci_marker) is what its own gate runs exercise (B627636de73).
        full_env = TB.with_shim_on_path(full_env, cwd)
        # A command gate IS a shell command line the operator wrote in gates.toml, run by the
        # one CommandRunner: it checks the executable is installed BEFORE running (under
        # `shell=True` a missing binary exits 127, indistinguishable from a suite that chose
        # to exit 127), ticks on THIS thread (the first keep-alive renewed the lease from a
        # background thread, and the log's parse cache and lock bookkeeping are
        # process-global and unlocked: roborev 827) and, on timeout, kills the whole process
        # group (Bed0f5b6d99).
        try:
            p, command, auto, lock_wait = _run_holding_the_suite_lock(
                gdef,
                cwd,
                cfg if cfg is not None else Config.load(cwd),
                full_env,
                on_tick,
                tick_s,
                log_host,
                {**(env or {}), **gdef.env},
            )
        except SL.SuiteBusy as busy:
            return "unavailable", {
                "reason": str(busy),
                "command": gdef.command,
                "waited_s": round(busy.waited_s, 6),
            }
    if not p.ran:
        return "unavailable", _unavailable_evidence(gdef, p)
    out = p.output
    ev = _run_evidence(gdef, cwd, p, out, command, auto, lock_wait)
    # The secret-shaped variable NAMES the command saw or lost (never values), and the mode.
    ev.update(env_evidence(conf))
    if keep_output is not None:
        # The full output the digest is over, so the digest can be checked. A log that
        # cannot be written is said so in the evidence; it does not change the outcome.
        try:
            ev["output_log"] = keep_output(out)
            if log_host:
                ev["output_log_host"] = log_host
        except (OSError, ValueError) as exc:  # ValueError: an encoding the log refused
            ev["output_log_error"] = str(exc)[:200]
    outcome, why = classify_exit(gdef, p.code, out)
    if why:
        ev["reason"] = why
    if outcome == "failed":
        # Only a FAILURE is worth the git calls: a pass under drift is main's command
        # passing here, which is what the gate asks, and an unavailable already says so.
        outcome = _account_for_drift(gdef, cwd, p.code, out, ev)
    _keep_cut_failing_ids(gdef, cwd, out, ev)
    if rc_key:
        ev["cache_key"] = rc_key[:16]  # which code, command and environment this result is about
    RC.store(cwd, rc_key, outcome, ev, conf)  # only passed and failed are kept
    return outcome, ev


def _keep_cut_failing_ids(gdef: GateDef, cwd: Path, out: str, ev: dict[str, Any]) -> None:
    """Keep a ci / unit_tests full-suite failure's WHOLE failing list aside as a committed blob,
    linked from the evidence as ``failing_ids`` (the evidence caps the list to a sample):
    ``gate_baseline`` reads it back to measure the failure on the base, so
    ``[gates].baseline_red_auto`` can accept it, and a teammate reads all ids from the record
    (B86370c6924, after B69d1c0ff00). A run that could not be kept is dropped: the outcome it
    follows is unchanged."""
    if gdef.id not in ("ci", "unit_tests") or not ev.get("failed_tests_more"):
        return
    from .baseline import write_full  # deferred, as run_log_writer does

    try:
        stub = write_full(
            W.repo_root(cwd), str(ev["tree_sha"]), [f["id"] for f in failed_tests(out)]
        )
    except (OSError, ValueError, KeyError):
        return
    if stub:
        ev["failing_ids"] = stub


class Classified(NamedTuple):
    """A command gate's outcome and the reason for it ("" for a plain pass or fail)."""

    outcome: GateOutcome
    reason: str = ""


_BLOCKED_ON = re.compile(
    r"^(blocked on [^\n]+? since (?:\d{2}:\d{2}:\d{2}|an unknown time)"
    r", you are #\d+ in the queue)$",
    re.M,
)


def _blocked_on(output: str) -> str:
    """The last "blocked on <holder> since <time>, you are #k in the queue" line of a command's
    output (`ddflow ci run` says it when the host suite lock stayed taken), else ""."""
    found = _BLOCKED_ON.findall(output)
    return found[-1].strip() if found else ""


#: The signals that mean the run was CUT OFF from outside (a harness timeout, a `kill`, a
#: terminal hangup/interrupt), not a verdict. A crash (SIGSEGV, SIGABRT, SIGBUS, SIGFPE,
#: SIGILL) is the command's own failure and stays FAILED -- only these read as unavailable.
_CUT_OFF_SIGNALS = frozenset({"SIGHUP", "SIGINT", "SIGQUIT", "SIGTERM", "SIGKILL"})


def _signal_death(code: int | None) -> str:
    """The delivery signal that cut a command's process off from outside, else "".

    Python reports a signalled DIRECT child as a NEGATIVE return code (``-N``): that is the
    one trustworthy form, because a shell only reports the positive ``128+N`` for a child of
    a COMPOUND command it survived, and that is indistinguishable from a command that exits
    that code itself (``exit 137`` would read as "killed by SIGKILL" and downgrade a real
    failure to UNAVAILABLE). A kill read as ``failed`` was what left a cut-off ``ci`` run
    stuck as "queued 11m of 15m elapsed" forever (B8664a1e0c6).
    """
    if not isinstance(code, int) or isinstance(code, bool) or code >= 0:
        return ""
    try:
        name = signal.Signals(-code).name
    except ValueError:
        return ""
    return name if name in _CUT_OFF_SIGNALS else ""


def classify_exit(gdef: GateDef, code: int, output: str) -> Classified:
    """`(outcome, reason)` for a command that RAN. The reason is "" for a plain pass/fail.

    The gate's declared exit codes and output patterns first, then the POSIX default.
    A command killed by a signal is UNAVAILABLE (its checks were cut off, not failed).
    A pattern that does not compile is UNAVAILABLE naming the knob: a broken verdict
    rule decides nothing, and guessing either way would be a verdict nobody gave.
    """
    if code in gdef.unavailable_exits:
        blocked = _blocked_on(output) if gdef.id == "ci" else ""
        if blocked:  # the host suite lock: say who, not only that exit 2 means unavailable
            return Classified(
                GateOutcome.UNAVAILABLE,
                (
                    f"{blocked} (the full-suite lock, wait limit [ci].suite_wait_s; exit {code} is "
                    f"declared UNAVAILABLE for this gate): the tool could not run. NOT a failing check."
                ),
            )
        return Classified(
            GateOutcome.UNAVAILABLE,
            (
                f"exit {code} is declared UNAVAILABLE for this gate (unavailable_exits): the "
                f"tool could not do its job. NOT a failing check."
            ),
        )
    if code in gdef.partial_exits:
        return Classified(
            GateOutcome.PARTIAL, f"exit {code} is declared PARTIAL for this gate (partial_exits)"
        )
    if death := _signal_death(code):
        return Classified(
            GateOutcome.UNAVAILABLE,
            f"the command was killed by {death} (exit {code}): the run was cut off before it "
            f"finished, so there is no verdict. Not a failing check.",
        )
    if code != 0:
        return Classified(GateOutcome.FAILED, "")
    try:
        if gdef.fail_output and re.search(gdef.fail_output, output, re.M):
            return Classified(
                GateOutcome.FAILED,
                f"exit 0, but the output matches fail_output /{gdef.fail_output}/",
            )
        if gdef.require_output and not re.search(gdef.require_output, output, re.M):
            return Classified(
                GateOutcome.UNAVAILABLE,
                (
                    f"exit 0, but the output lacks require_output /{gdef.require_output}/: the "
                    f"tool did not demonstrably do its job. NOT a pass."
                ),
            )
    except re.error as exc:
        return Classified(
            GateOutcome.UNAVAILABLE, f"gate {gdef.id!r} has an invalid output pattern ({exc})"
        )
    return Classified(GateOutcome.PASSED, "")


#: The executable pre-flight and the shell-word list moved to the one CommandRunner; these
#: names stay so `gates._missing_executable` and the rest keep working.
_SHELL_META = cmdrunner.SHELL_META
_SHELL_BUILTINS = cmdrunner.SHELL_WORDS
_missing_executable = cmdrunner.executable_missing
_looks_like_not_found = cmdrunner.looks_like_not_found


def capture_test_durations(repo, item_id: str, gate: str, xml_report: str, workers: int) -> dict:
    """PM-test-durations: parse a gate's junit report, fold the per-test durations into the
    local ring, and return only the ROLLUP (count, top slowest, per-file totals, skew,
    serial-equivalent seconds, critical-path floor) to ride the gate's evidence. The runner's
    own pytest/junit output feeds this; other stacks plug the same parse_junit port. A report
    that cannot be parsed is ``{"unavailable": True}``, never zero."""
    try:
        cases = testtimes.parse_junit(xml_report)
        testtimes.fold(cases, repo, gate)
        return testtimes.rollup(cases, workers)
    except (OSError, ValueError, SyntaxError):  # ElementTree.ParseError is a SyntaxError
        return {"unavailable": True, "item": item_id, "gate": gate}
