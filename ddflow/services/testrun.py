"""`ddflow tests --run`: run a project's tests on any stack and answer in a few lines.

What runs is the project's own command (`[test].command`, else the unit_tests gate's), narrowed
to the tests the change reaches where the stack allows it. It runs through the command gate's own
runner, so environment, timeout, suite slot and workers are the gate's. The whole output and every
failing id are stored; only the answer is trimmed. A run here is never a gate record.

Ports and adapters: the runner kinds are the `TestRunner` port (`services.testrunner`), the
process is the gate runner's, files go through `infra.fsio`. Surfaces only call `api.testrun`.
"""

from __future__ import annotations

import dataclasses
import json
import re
import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.clock import Clock
from ..adapters.entropy import DEFAULT as ENTROPY
from ..config import Config
from ..core.clock import compact_at
from ..core.digest import content_digest
from ..infra import fsio
from . import jobs
from . import prompts as P
from . import testrunner as TRN
from . import testselect as TS
from .flakes import failed_tests
from .gates.defs import GateDef, load_gates
from .gates.runner import run_command_gate
from .gates.testcmd import suggested_test_command
from .testscope import limits

PASSED = "passed"
FAILED = "failed"
#: Exit 0 from a command whose output names no test: said as that, never as "passed", and
#: ddflow's own exit is then 2.
EXIT_ZERO = "exit0"
NO_TESTS = "no-tests"
UNAVAILABLE = "unavailable"
#: Detached, no result yet.
RUNNING = "running"

_STORE = "testruns"
#: A run in these states says nothing about its tests.
_SILENT = (UNAVAILABLE, RUNNING)


@dataclass
class Plan:
    """What one run is: the command, its scope, and why. ``refused`` / ``nothing`` say why
    there is no run."""

    command: str = ""
    base_command: str = ""
    scope: str = ""  #: "selected" | "whole" | "failed"
    why: str = ""
    refused: str = ""
    nothing: str = ""


@dataclass
class Run:
    """The stored result of one run."""

    id: str
    key: str
    status: str
    command: str
    base_command: str
    scope: str
    why: str = ""
    tree_sha: str = ""
    exit: int | None = None
    elapsed_s: float = 0.0
    passed: int | None = None
    reason: str = ""
    failures: list[dict[str, str]] = field(default_factory=list)
    log: str = ""  #: the whole output, relative to the project
    #: Of a detached run: the wall time after which one with no result is given up (0: none).
    deadline: float = 0.0
    #: Of a detached run: the wall time by which its launcher has written its pid.
    pid_by: float = 0.0


def configured(repo: Path, cfg: Config) -> tuple[str, int]:
    """(the command `[test]` or the unit_tests gate names, the seconds it may take)."""
    gate = load_gates(repo, cfg).get("unit_tests")
    command = cfg.test.command.strip() or (gate.command.strip() if gate else "")
    return command, cfg.test.timeout_s or (gate.timeout_s if gate else GateDef(id="").timeout_s)


def one_test(repo: Path, cfg: Config, tree: Path) -> str:
    """The command that runs a test by its name in ``tree`` as the project runs its suite, TEST_FILE.py
    and TEST_NAME standing for it; "" when no runner says how. Never an error: it only informs.

    Ports and adapters: no new port and no IO of its own; the project's files are read by
    `gates.testcmd`, the gate definitions by `gates.defs`, as for `ddflow tests`."""
    try:
        command = configured(repo, cfg)[0] or suggested_test_command(tree)
        runner = TRN.resolve(command, cfg, tree) if command else None
        if runner is None:
            return ""
        named = "TEST_FILE.py::TEST_NAME" if runner is TRN.PYTEST else "TEST_NAME"
        found = TS.run_command(command, [named], tree, cfg)
    except (ValueError, OSError):
        return ""
    return found.replace(" -n {workers}", "").replace("{workers}", "1")  # one test, one worker


def plan(cfg: Config, tree: Path, base: str, command: str) -> Plan:
    """Which command ``tree``'s change calls for: the tests it reaches, else the whole one."""
    if not command:
        return Plan(nothing="no test command is configured")
    runner = TRN.resolve(command, cfg, tree)
    if runner is not TRN.PYTEST:
        return _whole(cfg, command, "ddflow cannot select tests by changed files for this stack")
    sel = TS.select(tree, base, **limits(cfg))
    if sel is None:
        return _whole(cfg, command, f"git could not say what changed since {base}")
    if sel.full:
        return _whole(cfg, command, sel.full, wide=True)
    if not sel.tests:
        return Plan(nothing=f"no test reaches the {len(sel.changed)} changed file(s) since {base}")
    narrowed = TS.run_command(command, [t.path for t in sel.tests], tree, cfg)
    if not narrowed:
        return _whole(cfg, command, "the command cannot be narrowed to the selected files")
    return Plan(narrowed, command, "selected", f"{len(sel.tests)} test file(s) reach the change")


def _whole(cfg: Config, command: str, why: str, *, wide: bool = False) -> Plan:
    setting = cfg.test.whole_suite
    if setting == "allow" or (setting == "when-unselectable" and not wide):
        return Plan(command, command, "whole", why)
    return Plan(
        refused=f"that would run the whole suite ({why}), and [test].whole_suite is {setting!r}"
    )


def rerun_plan(cfg: Config, tree: Path, last: Run | None) -> Plan:
    """Only the failed tests of ``last``."""
    if last is None:
        return Plan(nothing="no stored run here: run `ddflow tests --run` first")
    ids = list(dict.fromkeys(f["id"] for f in last.failures))
    if not ids:
        return Plan(nothing=f"run {last.id} ({last.status}) names no failing test")
    runner = TRN.resolve(last.base_command, cfg, tree)
    if runner is None or not runner.caps.can_narrow_by_id:
        return Plan(nothing="this runner cannot narrow a run to named tests")
    some = ids[: cfg.test.rerun_max]
    command = runner.narrow(last.base_command, some, tree)
    if not command:
        return Plan(nothing="the command cannot be narrowed to the failed tests")
    cut = f", the first {len(some)} of {len(ids)}" if len(some) < len(ids) else ""
    return Plan(command, last.base_command, "failed", f"the failures of run {last.id}{cut}")


def execute(
    repo: Path,
    cfg: Config,
    tree: Path,
    key: str,
    plan_: Plan,
    timeout_s: int,
    *,
    on_tick: Callable[[], None] | None = None,
    tick_s: float = 0,
    run_id: str = "",
) -> Run:
    """Run ``plan_`` in ``tree`` and store the result under ``key``."""
    # A whole suite is one on this host: the unit_tests id takes the suite slot.
    gate = "unit_tests" if plan_.scope == "whole" else "test_run"
    # A cached result has no output to read, so this run is never answered from the cache.
    conf = dataclasses.replace(cfg, resultcache=dataclasses.replace(cfg.resultcache, enabled=False))
    rid = run_id or new_id()
    record = _record_of(repo, key, rid) if run_id else None
    stamp = record.stem.removesuffix(f"-{rid}") if record else compact_at()
    log = _folder(repo, key) / f"{stamp}-{rid}.log"
    seen: list[str] = []

    def keep(out: str) -> str:
        seen.append(out)
        fsio.replace_text(log, out.encode("utf-8", "replace").decode("utf-8"), fsync=False)
        return log.relative_to(repo).as_posix()

    outcome, ev = run_command_gate(
        GateDef(id=gate, title="test run", command=plan_.command, timeout_s=timeout_s),
        tree, keep_output=keep, cfg=conf, on_tick=on_tick, tick_s=tick_s,
    )  # fmt: skip
    out = seen[-1] if seen else ""
    run = Run(
        rid, key, str(outcome), plan_.command, plan_.base_command, plan_.scope, plan_.why,
        tree_sha=str(ev.get("tree_sha", "")), exit=ev.get("exit"),
        elapsed_s=float(ev.get("elapsed_s") or 0), reason=str(ev.get("reason", "")),
        log=log.relative_to(repo).as_posix() if seen else "",
    )  # fmt: skip
    _judge(run, out, TRN.resolve(plan_.command, cfg, tree))
    _store(repo, cfg, run, stamp)
    return run


def new_id() -> str:
    return "r" + ENTROPY.token_hex(8)


def detach(
    repo: Path,
    cfg: Config,
    tree: Path,
    run: Run,
    argv: list[str],
    agent: str,
    timeout_s: int,
) -> None:
    """Record ``run`` as running, then start `ddflow tests ... --record <id>` detached in
    ``tree``. The child stores the result under the same id; only it rewrites the record, which
    is written before the child exists. Its pid goes beside it."""
    stamp = compact_at()
    folder = _folder(repo, run.key)
    output = folder / f"{stamp}-{run.id}.launch"
    words = [sys.executable, "-P", "-m", "ddflow", "--repo", str(Path(repo).resolve())]
    words += (["--agent", agent] if agent else []) + [*argv, "--record", run.id]
    root = shlex.quote(str(Path(__file__).resolve().parents[2]))  # THIS code, as `-P` needs
    command = f'PYTHONPATH={root}"${{PYTHONPATH:+:$PYTHONPATH}}" {shlex.join(words)}'
    run.log = output.relative_to(repo).as_posix()
    # A run with no time limit (0) is given up only when its process is gone.
    run.deadline = CLOCK.wall() + timeout_s + cfg.test.detach_grace_s if timeout_s > 0 else 0.0
    run.pid_by = CLOCK.wall() + cfg.test.detach_grace_s
    _store(repo, cfg, run, stamp)
    try:
        pid = jobs.launch(command, tree, output)
    except (OSError, RuntimeError) as exc:
        run.status, run.reason = UNAVAILABLE, f"could not start the run: {exc}"
        _store(repo, cfg, run, stamp)
        return
    fsio.replace_text(folder / f"{stamp}-{run.id}.pid", str(pid), fsync=False)


def _record_of(repo: Path, key: str, run_id: str) -> Path | None:
    return next(
        iter((Path(repo) / ".ddflow" / "local" / _STORE / key).glob(f"*-{run_id}.json")), None
    )


def wait_for(repo: Path, run_id: str, seconds: float, clock: Clock = CLOCK) -> Run | None:
    """The stored run once it has a result, else as it stands after ``seconds``."""
    end = clock.monotonic() + seconds
    while True:
        run = find_run(repo, run_id)
        if (run is not None and run.status != RUNNING) or clock.monotonic() >= end:
            return run
        clock.sleep(0.2)


def _judge(run: Run, out: str, runner: Any) -> None:
    """Read ``out``: the failing tests, and whether exit 0 may be called a pass."""
    if run.status == PASSED:
        if runner is None:
            run.status = EXIT_ZERO
        elif runner.ran_nothing(out):
            run.status = NO_TESTS
        else:
            run.passed = runner.counts(out).get("passed")
    elif run.status == FAILED:
        run.failures = [{k: str(v) for k, v in row.items()} for row in failed_tests(out)]
        if runner is not None:
            run.passed = runner.counts(out).get("passed")


# -- the store --------------------------------------------------------------------------------


def key_of(item: str, tree: Path) -> str:
    """Where the runs of an item, or else of a tree, are kept: one folder name."""
    if not item:
        return "tree-" + content_digest(str(tree), length=8)
    if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,120}", item):
        return item
    # Clipped: a file name has a limit; the digest keeps two long names apart.
    return re.sub(r"[^A-Za-z0-9_-]+", "-", item)[:80] + "-" + content_digest(item, length=8)


def _root(repo: Path) -> Path:
    return fsio.ensure_ignored_dir(
        Path(repo) / ".ddflow" / "local" / _STORE, comment="test run results: machine-local"
    )


def _folder(repo: Path, key: str) -> Path:
    where = _root(repo) / key
    where.mkdir(parents=True, exist_ok=True)
    return where


def _store(repo: Path, cfg: Config, run: Run, stamp: str) -> None:
    where = _folder(repo, run.key)
    record = next(iter(where.glob(f"*-{run.id}.json")), where / f"{stamp}-{run.id}.json")
    fsio.replace_text(record, json.dumps(dataclasses.asdict(run)), fsync=False)
    records = sorted(where.glob("*.json"))
    # The newest run that says something about the tests stays, however many could not run since.
    read = {p: _read(p) for p in records}
    told = next((p for p in records[::-1] if (r := read[p]) and r.status not in _SILENT), None)
    for old in records[: max(0, len(records) - cfg.test.keep_runs)]:
        # Never the one just written, the newest that says something, or one still running.
        if old in (told, record) or ((r := read[old]) and r.status == RUNNING):
            continue
        old.unlink(missing_ok=True)
        for kind in (".log", ".launch", ".pid"):
            old.with_suffix(kind).unlink(missing_ok=True)


def _read(path: Path) -> Run | None:
    try:
        run = Run(**json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return None
    if run.status == RUNNING and _over(path, run):
        run.status = UNAVAILABLE
        run.reason = f"the detached run ended without a result; see {run.log}"
    return run


def _over(record: Path, run: Run) -> bool:
    """A run with no result whose process is gone, or whose time is up (a reused pid)."""
    try:
        pid = int(record.with_suffix(".pid").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pid = 0
    now = CLOCK.wall()
    if run.deadline and now > run.deadline:
        return True
    # With no pid its launcher died between the record and the launch: nothing else would end it.
    return not jobs.alive(pid) if pid else bool(run.pid_by) and now > run.pid_by


def last_run(repo: Path, key: str) -> Run | None:
    """The most recently started run of ``key`` that says something about its tests: one that
    could not run, or has no result yet, does not hide the failures before it."""
    for path in sorted((Path(repo) / ".ddflow" / "local" / _STORE / key).glob("*.json"))[::-1]:
        if (run := _read(path)) is not None and run.status not in _SILENT:
            return run
    return None


def find_run(repo: Path, run_id: str) -> Run | None:
    for path in (Path(repo) / ".ddflow" / "local" / _STORE).glob("*/*.json"):
        if path.stem.endswith(f"-{run_id}"):
            return _read(path)
    return None


def output_of(repo: Path, run: Run) -> str:
    try:
        return (Path(repo) / run.log).read_text(encoding="utf-8") if run.log else ""
    except OSError:
        return ""


# -- the answer -------------------------------------------------------------------------------


def _clip(line: str, chars: int) -> str:
    return line if len(line) <= chars else line[: chars - 3] + "..."


def _bounded(lines: list[str], chars: int, more: str) -> str:
    kept: list[str] = []
    size = 0
    for line in lines:
        if size + len(line) + 1 > chars:
            kept.append(f"... cut at {chars} characters; {more}")
            break
        kept.append(line)
        size += len(line) + 1
    return "\n".join(kept)


def headline(run: Run) -> str:
    seconds = f"{run.elapsed_s:.0f}s"
    # A rerun cut at [test].rerun_max proves nothing about the rest: said on every answer.
    some = f"; {run.why}" if run.scope == "failed" and ", the first " in run.why else ""
    ran = f"({run.scope}, {seconds}{some})"
    if run.status == RUNNING:
        return (
            f"tests: still running ({run.scope}); the result comes with "
            f"`ddflow tests --show {run.id}`  run {run.id}"
        )
    if run.status == PASSED:
        count = f" {run.passed}" if run.passed is not None else ""
        return f"tests: passed{count} {ran}  run {run.id}"
    if run.status == EXIT_ZERO:
        return (
            f"tests: the command exited 0 {ran}; this runner reports no per-test results"
            f"  run {run.id}"
        )
    if run.status == NO_TESTS:
        return f"tests: no tests ran {ran}; that is not a pass  run {run.id}"
    if run.status == UNAVAILABLE:
        return f"tests: could not run {ran}: {run.reason}  run {run.id}"
    named = len({f["id"] for f in run.failures})
    of = f" ({run.passed} passed)" if run.passed is not None else ""
    what = f"{named} test(s){of}" if named else f"exit {run.exit}"
    return f"tests: FAILED {what} {ran}  run {run.id}"


def answer(cfg: Config, run: Run, output: str) -> str:
    """The few lines a model reads after a run; a rerun of failures shows their output too."""
    chars, width = cfg.test.max_chars, cfg.test.line_chars
    lines = [_clip(headline(run), width)]
    if run.status != FAILED:
        return "\n".join(lines)
    if run.scope == "failed":
        return details(cfg, run, output, [])
    lines += _failure_lines(cfg, run.failures)
    if not run.failures:
        lines.append("this output names no test; its last lines:")
        lines += [_clip(line, width) for line in _tail(output, cfg.test.tail_lines)]
    footer = f"detail: ddflow tests --show {run.id}" + (
        "   rerun: ddflow tests --failed" if run.failures else ""
    )
    return _bounded(lines, chars - len(footer) - 1, f"`ddflow tests --show {run.id}`") + (
        "\n" + footer
    )


def _failure_lines(cfg: Config, failures: list[dict[str, str]]) -> list[str]:
    shown = failures[: cfg.test.max_failures]
    lines = [
        _clip(f"  {f['id']}  {' '.join(f.get('why', '').split())}".rstrip(), cfg.test.line_chars)
        for f in shown
    ]
    if len(failures) > len(shown):
        lines.append(f"  (+{len(failures) - len(shown)} more)")
    return lines


def _tail(output: str, count: int) -> list[str]:
    return output.rstrip().splitlines()[-count:] if count else []


def _section(body: list[str], name: str) -> int | None:
    """pytest's header of this very test: `____ Class.test_a ____`, or that of an error in its
    setup or teardown. Where two files have the same one, the section whose traceback starts in
    the file (the test's own frame comes first), else one that names it at all."""
    file, _, qualified = name.partition("::")
    title = re.escape((qualified or file).replace("::", "."))
    header = re.compile(rf"^_{{3,}} (?:ERROR at (?:setup|teardown) of )?{title} _{{3,}}")
    heads = [i for i, line in enumerate(body) if header.match(line)]
    ends = [i for i, line in enumerate(body) if line.startswith(("___", "===", "---"))]
    frames: dict[int, list[str]] = {}
    for at in heads:
        end = next((i for i in ends if i > at), len(body))
        # A location starts its line, and its path may hold spaces; source lines are indented
        # and pytest's own start with ">" or "E".
        frames[at] = [m[1] for x in body[at:end] if (m := re.match(r"(?![>E]?\s)(.+?):\d+:", x))]
    own = [at for at in heads if frames[at][:1] == [file]]
    return next(iter(own or [at for at in heads if file in frames[at]] or heads), None)


def _where(body: list[str], name: str) -> int | None:
    """The line where the output of the named test begins. Its own section header first (pytest
    prints the traceback under it and repeats the id in the summary at the end); else the first
    line that names it, a summary line only when nothing else does. A name counts only where it
    stands alone: `test_a` takes no output of `test_ab` or `x[test_a-1]`."""
    short = name.rsplit("::", maxsplit=1)[-1]
    said = re.compile(
        rf"(?:^|(?<=[\s(,])|(?<=::))(?:{re.escape(name)}|{re.escape(short)})(?=$|[\s:,()\]])"
    )
    named = [i for i, line in enumerate(body) if said.search(line)]
    told = [i for i in named if not body[i].startswith(("FAILED ", "ERROR "))]
    head = _section(body, name)
    return head if head is not None else next(iter(told or named), None)


def details(cfg: Config, run: Run, output: str, ids: list[str]) -> str:
    """The output of the named failures (all of them without ``ids``), bounded."""
    chosen = [f for f in run.failures if not ids or f["id"] in ids]
    lines = [headline(run), f"command: {run.command}"]
    lines += [f"  {f['id']}  {f.get('why', '')}".rstrip() for f in chosen]
    body = output.rstrip().splitlines()
    missing = False
    for name in ids:
        at = _where(body, name)
        if at is not None:
            lines += [f"--- {name}", *body[at : at + cfg.test.tail_lines * 2]]
        else:
            lines.append(f"--- {name} is not named in the output; its last lines follow")
            missing = True
    if not ids or missing:
        lines += ["--- last lines of the output", *_tail(output, cfg.test.tail_lines * 4)]
    more = f"the whole output is in {run.log}"
    return _bounded([_clip(x, cfg.test.line_chars) for x in lines], cfg.test.max_chars * 4, more)


def instruction(cfg: Config, repo: Path, why: str, command: str, item: str) -> str:
    """What an agent is told where ddflow cannot run or read the tests
    (`prompts/test_fallback.md`, which a project or company may replace)."""
    own = cfg.prompts.test_fallback
    template = P.resolve("test_fallback", repo, {"test_fallback": own} if own else {})
    return P.render(template, why=why, command=command, item=item).strip()
