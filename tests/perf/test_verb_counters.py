"""What each verb costs in log reads, folds and plans, held to a baseline that only shrinks
(PF-verb-read-counters, r-perf-budget).

Each row runs the real command line in a fresh interpreter on a small throwaway project,
once for a named caller and once for one ddflow must name itself. The counts do not depend on
the host or on the size of the log, so a verb that starts to read the log twice fails here.

A row that costs MORE than its baseline fails: fix the verb. One that costs LESS passes and warns
with the line to put there: until somebody lowers the row, that gain can be lost again unseen.
(It does not fail, because two good changes that meet on main would turn it red.) Raising a
baseline is the operator's decision; say why in the commit.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import tomllib
import types
import warnings
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from helpers import git_quiet

from ddflow.infra.log import EventLog
from ddflow.services import logfixture
from ddflow.services import perfcounters as PC
from ddflow.services.perfcounters_child import Meter

BASELINE = Path(__file__).with_name("verb_counters_baseline.toml")
#: The counters held to the baseline; `measure` reports more, for a reader.
PINNED = ("reads", "folds", "plans")
#: What `--version` may import: it answers before the CLI is loaded.
VERSION_MODULES = 10
#: A cut for a hung command, far past any measured one on a loaded host.
TIMEOUT_S = 300.0

#: A change to any of these can change a count without an import of this file.
GOVERNS = ("ddflow/**", "tests/perf/**")

_PROMPT = json.dumps({"session_id": "s1", "prompt": "is the soft upgrade done?"})
_TOOL = json.dumps({"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "ls"}})

_HANDSHAKE = (
    {
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "counters", "version": "1"},
        },
    },
    {"method": "notifications/initialized"},
)
_SHOW = {"method": "tools/call", "params": {"name": "ddflow_show", "arguments": {"id": "T1"}}}


class Verb(NamedTuple):
    argv: tuple[str, ...]
    stdin: str = ""
    exit: int = 0
    module: str = "ddflow"


def _mcp(shows: int) -> Verb:
    """One client's whole conversation with a new server: the handshake, then ``shows`` calls."""
    talk = (*_HANDSHAKE, *({"id": n, **_SHOW} for n in range(2, 2 + shows)))
    lines = "".join(json.dumps({"jsonrpc": "2.0", **message}) + "\n" for message in talk)
    return Verb((), lines, module="ddflow.surfaces.mcp")


VERBS: dict[str, Verb] = {
    "attest": Verb(("approvals", "attest", "--all"), exit=2),  # nothing is pending
    "brief": Verb(("brief",)),
    "bug search": Verb(("bug", "search", "upgrade")),
    "coordinator-report": Verb(("coordinator-report",)),
    "doctor": Verb(("doctor",)),
    "gate record": Verb(
        ("gate", "record", "T1", "rules", "--outcome", "passed", "--evidence", "read the rules")
    ),
    "gate status": Verb(("gate", "status", "T1")),
    "hook pre_tool": Verb(("hooks", "run", "pre_tool", "--harness", "claude"), _TOOL),
    "hook prompt": Verb(("hooks", "run", "prompt", "--harness", "claude"), _PROMPT),
    "list bug": Verb(("list", "bug")),
    "list phase": Verb(("list", "phase")),
    "list task": Verb(("list", "task")),
    "mcp start": _mcp(0),
    "mcp start and one show": _mcp(1),
    "mcp start and two shows": _mcp(2),
    "next": Verb(("next",)),
    "phase tasks": Verb(("phase", "list", "--tasks", "P1")),
    "plan request": Verb(("plan", "request", "is the soft upgrade done")),
    "recall": Verb(("recall", "upgrade")),
    "search": Verb(("search", "upgrade")),
    "session list": Verb(("session", "list")),
    "session prompt": Verb(("session", "prompt", "s1", "--text", "hello")),
    "show": Verb(("show", "T1")),
    "show many": Verb(("show", "--compact", "T1", "T2", "P1")),
    "similar": Verb(("similar", "upgrade fault")),
    "status": Verb(("status",)),
}
CALLERS = {"named": "w1", "unnamed": ""}
ROWS = [(verb, caller) for verb in VERBS for caller in CALLERS]


def make_project(repo: Path) -> Path:
    """A git project whose log has the shape of a real one and one record of each kind asked."""
    repo.mkdir(parents=True)
    git_quiet(repo, "init", "-q", "-b", "main")
    for k, v in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
        git_quiet(repo, "config", k, v)
    (repo / "README.md").write_text("# p\n", encoding="utf-8")
    git_quiet(repo, "add", "README.md")
    git_quiet(repo, "commit", "-qm", "init")
    logfixture.generate(repo / ".ddflow" / "events", 300, seed=5, agents=3)
    log = EventLog(repo, "w1")
    log.append("phase.added", "P1", {"title": "soft upgrade"})
    for item in ("T1", "T2"):
        log.append("task.added", item, {"title": f"upgrade step {item}", "parent": "P1"})
    log.append("bug.found", "B1", {"summary": "upgrade fault", "severity": "high"})
    log.append("session.started", "s1", {"agent": "w1"})
    return repo


def cost(project: Path, where: Path, verb: str, caller: str) -> dict[str, Any]:
    """The counters of one row, on its own copy of ``project``."""
    shutil.copytree(project, where / "p")
    v = VERBS[verb]
    return PC.measure(
        where / "p",
        list(v.argv),
        home=where,
        timeout_s=TIMEOUT_S,
        agent=CALLERS[caller],
        stdin=v.stdin,
        expect=v.exit,
        module=v.module,
    )


class Verdict(NamedTuple):
    worse: list[str]
    better: list[str]


def judge(row: str, got: dict[str, Any], held: dict[str, int] | None) -> Verdict:
    """Where a measured row costs more than its baseline, and where less. A counter the row
    leaves out was not exercised when it was recorded."""
    if held is None:
        return Verdict([f"{row}: no row in {BASELINE.name}; it is {_row_text(row, got)}"], [])
    out = Verdict([], [])
    for c in PINNED:
        now, then = got[c], held.get(c, PC.NOT_EXERCISED)
        if now == then:
            continue
        less = now == PC.NOT_EXERCISED or (then != PC.NOT_EXERCISED and now < then)
        (out.better if less else out.worse).append(f"{row}: {c} {now}, the baseline says {then}")
    return out


def _row_text(row: str, got: dict[str, Any]) -> str:
    ran = [f"{c} = {got[c]}" for c in PINNED if got[c] != PC.NOT_EXERCISED]
    return f'"{row}" = {{ {", ".join(ran)} }}'


def _baseline() -> dict[str, dict[str, int]]:
    return tomllib.loads(BASELINE.read_text(encoding="utf-8"))["verbs"]


@pytest.fixture(scope="module")
def project(tmp_path_factory) -> Path:
    return make_project(tmp_path_factory.mktemp("counters") / "seed")


@pytest.mark.parametrize(("verb", "caller"), ROWS, ids=[f"{v}, {c}" for v, c in ROWS])
def test_the_verb_costs_what_its_baseline_says(project, tmp_path, verb, caller):
    row = f"{verb}, {caller}"
    got = cost(project, tmp_path, verb, caller)
    verdict = judge(row, got, _baseline().get(row))
    assert not verdict.worse, "a regression: " + "; ".join(verdict.worse)
    if verdict.better:
        # Not a failure: two good changes that meet on main must not turn it red.
        warnings.warn(f"lower this row to keep the gain: {_row_text(row, got)}", stacklevel=1)


def test_every_baseline_row_is_measured():
    assert sorted(_baseline()) == sorted(f"{v}, {c}" for v, c in ROWS)


def test_a_planted_extra_load_is_a_regression(project, tmp_path, monkeypatch):
    """The counters see it, and the row says so."""
    plant = (
        " import importlib, pathlib; real = m.runpy.run_module;"
        " m.runpy.run_module = lambda *a, **k: (importlib.import_module('ddflow.api._base')"
        "._load_fresh(pathlib.Path.cwd()), real(*a, **k));"
    )
    monkeypatch.setattr(PC, "_BOOT", PC._BOOT.replace(" m.main(", f"{plant} m.main("))
    row = "list task, named"
    worse, better = judge(row, cost(project, tmp_path, "list task", "named"), _baseline()[row])
    assert len(worse) == 2 and not better, worse


def test_a_gain_passes_and_says_which_line_keeps_it():
    got = {"reads": 1, "folds": 1, "plans": PC.NOT_EXERCISED}
    assert judge("r", got, {"reads": 2, "folds": 1}) == ([], ["r: reads 1, the baseline says 2"])
    gone = judge("r", got, {"reads": 1, "folds": 1, "plans": 1})
    assert gone == ([], ["r: plans not exercised, the baseline says 1"])
    assert _row_text("r", got) == '"r" = { reads = 1, folds = 1 }'


def test_one_counter_may_not_pay_for_another():
    got = {"reads": 1, "folds": 3, "plans": PC.NOT_EXERCISED}
    worse, better = judge("r", got, {"reads": 2, "folds": 1})
    assert worse == ["r: folds 3, the baseline says 1"] and len(better) == 1


def test_a_command_that_ends_without_the_interpreters_shutdown_is_measured(capsys):
    """A short command leaves through `hard_exit`: nothing after it runs, the counts included."""
    meter, ended = Meter(), []
    module = types.SimpleNamespace(__name__="ddflow.adapters.proc", hard_exit=ended.append)
    meter.wrap(module)
    meter.counts["reads"] = 3
    module.hard_exit(2)
    got = PC._counters(capsys.readouterr().out)
    assert ended == [2] and (got["exit"], got["reads"]) == (2, 3)


def test_a_command_whose_reader_is_gone_still_ends(monkeypatch):
    """The counts are best effort, the exit is not: a closed pipe must not keep a command alive."""
    meter, ended = Meter(), []
    module = types.SimpleNamespace(__name__="ddflow.adapters.proc", hard_exit=ended.append)
    meter.wrap(module)

    def gone(_code):
        raise BrokenPipeError

    monkeypatch.setattr(meter, "write", gone)
    with contextlib.suppress(BrokenPipeError):  # the real `hard_exit` never returns
        module.hard_exit(2)
    assert ended == [2]


def test_a_shard_opened_by_a_relative_path_is_counted():
    meter = Meter()
    for path in (".ddflow/events/a.jsonl", Path("/p/.ddflow/events/a.jsonl"), "x/events/a.jsonl"):
        meter._audit("open", (path, "r", 0))
    assert meter.counts["shard_opens"] == 2


def test_a_command_that_prints_nothing_is_measured(project, tmp_path):
    v = VERBS["hook pre_tool"]
    got = PC.measure(project, list(v.argv), home=tmp_path, timeout_s=TIMEOUT_S, stdin=v.stdin)
    assert got["exit"] == 0


def test_a_path_that_did_not_run_is_not_a_zero(project, tmp_path):
    """`--version` answers without the log: its reads are not exercised, and it stays small."""
    got = PC.measure(project, ["--version"], home=tmp_path, timeout_s=TIMEOUT_S)
    assert got["reads"] == got["folds"] == got["plans"] == PC.NOT_EXERCISED
    assert got["modules"] <= VERSION_MODULES
    assert judge("r", got, {}) == ([], [])
    assert judge("r", {**got, "reads": 1}, {}).worse, "it starts to read"


def test_an_imported_function_nobody_called_is_not_a_zero(project, tmp_path):
    """`show` imports the planner's module and never plans."""
    got = cost(project, tmp_path, "show", "named")
    assert (got["reads"], got["plans"]) == (1, PC.NOT_EXERCISED)


def test_a_command_that_failed_was_not_measured(project, tmp_path):
    with pytest.raises(RuntimeError, match=r"not exercised, exit 1.*no such item"):
        PC.measure(project, ["show", "nope"], home=tmp_path, timeout_s=TIMEOUT_S)
