"""What each verb costs in log reads, folds and plans, held to a baseline that only shrinks
(PF-verb-read-counters, r-perf-budget).

Each row runs the real command line in a fresh interpreter on a small throwaway project,
once for a named caller and once for one ddflow must name itself. The counts do not depend on
the host or on the size of the log, so a verb that starts to read the log twice fails here.

A row that costs MORE than its baseline is a regression: fix the verb. A row that costs LESS
must lower its baseline in the same change, or the gain can be lost again unseen. Raising a
baseline is the operator's decision; say why in the commit.
A failing row prints the line to put there.
"""

from __future__ import annotations

import json
import shutil
import tomllib
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from helpers import git_quiet

from ddflow.infra.log import EventLog
from ddflow.services import logfixture
from ddflow.services import perfcounters as PC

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


def problems(row: str, got: dict[str, Any], held: dict[str, int] | None) -> list[str]:
    """What a measured row and its baseline disagree on. A counter the row leaves out was not
    exercised when it was recorded."""
    if held is None:
        return [f"{row}: no row in {BASELINE.name}; it is {_row_text(row, got)}"]
    out = []
    for c in PINNED:
        now, then = got[c], held.get(c, PC.NOT_EXERCISED)
        if now == then:
            continue
        better = now == PC.NOT_EXERCISED or (then != PC.NOT_EXERCISED and now < then)
        out.append(
            f"{row}: {c} {now}, the baseline says {then}: "
            + (f"lower the row to keep it: {_row_text(row, got)}" if better else "a regression")
        )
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
    found = problems(row, cost(project, tmp_path, verb, caller), _baseline().get(row))
    assert not found, "\n".join(found)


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
    found = problems(row, cost(project, tmp_path, "list task", "named"), _baseline()[row])
    assert len(found) == 2 and all("a regression" in f for f in found), found


def test_a_gain_must_be_kept():
    got = {"reads": 1, "folds": 1, "plans": PC.NOT_EXERCISED}
    assert problems("r", got, {"reads": 2, "folds": 1}) == [
        'r: reads 1, the baseline says 2: lower the row to keep it: "r" = { reads = 1, folds = 1 }'
    ]


def test_a_path_that_did_not_run_is_not_a_zero(project, tmp_path):
    """`--version` answers without the log: its reads are not exercised, and it stays small."""
    got = PC.measure(project, ["--version"], home=tmp_path, timeout_s=TIMEOUT_S)
    assert got["reads"] == got["folds"] == got["plans"] == PC.NOT_EXERCISED
    assert got["modules"] <= VERSION_MODULES
    assert problems("r", got, {}) == []
    assert "a regression" in problems("r", {**got, "reads": 1}, {})[0], "it starts to read"


def test_an_imported_function_nobody_called_is_not_a_zero(project, tmp_path):
    """`show` imports the planner's module and never plans."""
    got = cost(project, tmp_path, "show", "named")
    assert (got["reads"], got["plans"]) == (1, PC.NOT_EXERCISED)


def test_a_command_that_failed_was_not_measured(project, tmp_path):
    with pytest.raises(RuntimeError, match=r"not exercised, exit 1.*no such item"):
        PC.measure(project, ["show", "nope"], home=tmp_path, timeout_s=TIMEOUT_S)
