"""Naming the caller costs no extra load of the log (PP-identity-one-load).

The budgets are COUNTERS (whole-log reads and folds), counted in a real `ddflow` process that
nobody named: with DDFLOW_AGENT set the identity needs no lease, so the defect does not show.
The second half pins what must not move: who a pre-tool hook judges a write as.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from _cli_helpers import run_cli

from ddflow.api import _base as B
from ddflow.api.waves_auto import appender, own_appends
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra import log as L
from ddflow.infra.log import EventLog
from ddflow.services import identity as ID
from ddflow.services.identity_alias import declare
from ddflow.surfaces.cli import build_parser
from ddflow.surfaces.context import Ctx

ROOT = Path(__file__).resolve().parents[1]

#: Counts every whole-log read and fold of one CLI run, wherever the function was imported to,
#: and prints the pair as the last line of stderr.
COUNTER = """
import os, sys
from ddflow.core import model
from ddflow.infra.log import EventLog
n, busy = {"reads": 0, "folds": 0}, []
real_read, real_fold = EventLog.read_all, model.fold
def read_all(self, *a, **k):
    if busy:
        return real_read(self, *a, **k)
    n["reads"] += 1
    got = real_read(self, *a, **k)
    if n["reads"] == 1 and os.environ.get("TEST_BUSY_LOG"):  # another lane writes meanwhile
        busy.append(1)
        EventLog(self.root, "other-lane").append(
            "session.note", "s", {"text": "meanwhile", "item": "", "source": "t"})
        busy.clear()
    return got
def fold(*a, **k):
    n["folds"] += not busy
    return real_fold(*a, **k)
EventLog.read_all, model.fold = read_all, fold
from ddflow.surfaces import cli
import pkgutil, importlib, ddflow
for m in list(sys.modules.values()):
    if getattr(m, "__name__", "").startswith("ddflow") and getattr(m, "fold", None) is real_fold:
        m.fold = fold
try:
    code = cli.main(sys.argv[1:])
except SystemExit as e:
    code = e.code
sys.stdout.flush()
print("\\nCOUNTS", n["reads"], n["folds"], file=sys.stderr)
sys.exit(code)
"""


def _run(repo: Path, cwd: Path, *argv: str, stdin: str = "", env: dict | None = None):
    """(exit, stdout, stderr, reads, folds) of one unnamed `ddflow` process standing in ``cwd``."""
    full = {k: v for k, v in os.environ.items() if k != "DDFLOW_AGENT"}
    full |= {"PYTHONPATH": str(ROOT), **(env or {})}
    p = subprocess.run(
        [sys.executable, "-c", COUNTER, "--repo", str(repo), *argv],
        capture_output=True, text=True, cwd=cwd, env=full, input=stdin, timeout=300,
    )  # fmt: skip
    counts = [ln for ln in p.stderr.splitlines() if ln.startswith("COUNTS ")]
    assert counts, p.stdout + p.stderr
    _, reads, folds = counts[-1].split()
    return p.returncode, p.stdout, p.stderr, int(reads), int(folds)


def _hook(repo: Path, cwd: Path, tool: str, args: dict, *named: str, env: dict | None = None):
    payload = {"session_id": "s-1", "cwd": str(cwd), "tool_name": tool, "tool_input": args}
    return _run(
        repo, cwd, *named, "hooks", "run", "pre_tool", "--harness", "claude",
        stdin=json.dumps(payload), env=env,
    )  # fmt: skip


def _allowed(ran: tuple) -> bool:
    """The hook DECIDED to allow the call: an allowed call gets an empty
    reply, and a hook that crashed also lets it through, with a note."""
    code, out, err, *_ = ran
    notes = [ln for ln in err.splitlines() if ln.strip() and not ln.startswith("COUNTS ")]
    return code == 0 and not out.strip() and not notes


def _denied(stdout: str) -> str:
    """The reason the reply refuses the call with, "" when it allows it."""
    if not stdout.strip():
        return ""
    out = json.loads(stdout)["hookSpecificOutput"]
    return out["permissionDecisionReason"] if out.get("permissionDecision") == "deny" else ""


def _claim(repo: Path, item: str, lane: str) -> Path:
    code, out, err = run_cli(repo, "claim", item, agent=lane)
    assert code == 0, out + err
    return repo / ".ddflow" / "worktrees" / item


@pytest.fixture
def proj(repo, monkeypatch):
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    L._AGENT_ID_CACHE.clear()
    assert run_cli(repo, "init")[0] == 0
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text() + '\n[hooks]\nforbidden_commands = ["rm -rf"]\n')
    for item in ("L-1", "L-2"):
        code, out, err = run_cli(repo, "task", "add", item, "--title", item, "--globs", f"{item}/*")
        assert code == 0, out + err
    return repo


# -- the budgets ---------------------------------------------------------------------------


@pytest.mark.parametrize("words", [("show", "L-1"), ("next",)])
@pytest.mark.parametrize("where", ["primary", "lane"])
@pytest.mark.parametrize("log", ["quiet", "busy"])
def test_an_unnamed_read_verb_loads_the_log_once(proj, words, where, log):
    """``busy``: another lane appends while the log is being read, the normal case on a shared
    project (a load takes seconds there): only what it appended is read again."""
    tree = _claim(proj, "L-1", "lane-a")
    env = {"TEST_BUSY_LOG": "1"} if log == "busy" else None
    code, out, err, reads, folds = _run(proj, tree if where == "lane" else proj, *words, env=env)
    assert code == 0, out + err
    assert (reads, folds) == (1, 1), (words, where, log, reads, folds)


@pytest.mark.parametrize("log", ["quiet", "busy"])
def test_next_explains_an_interrupted_item_from_the_events_it_loaded(proj, log):
    _claim(proj, "L-1", "lane-a")
    lease = fold(EventLog(proj).read_all(), strict=False).items["L-1"].lease
    EventLog(proj, "lane-a").append(
        "lease.expired", "L-1", {"holder": "lane-a", "event": lease.event}
    )
    env = {"TEST_BUSY_LOG": "1"} if log == "busy" else None
    code, out, err, reads, folds = _run(proj, proj, "next", env=env)
    assert "L-1" in out + err and "INTERRUPTED" in out + err, out + err
    assert (reads, folds) == (1, 1), (code, log, reads, folds)


@pytest.mark.parametrize("where", ["primary", "lane"])
def test_an_allowed_bash_call_never_loads_the_log(proj, where):
    tree = _claim(proj, "L-1", "lane-a")
    cwd = tree if where == "lane" else proj
    code, out, err, reads, folds = _hook(proj, cwd, "Bash", {"command": "ls"})
    assert (code, _denied(out)) == (0, ""), out + err
    assert (reads, folds) == (0, 0), (where, reads, folds)


# -- who the hook judges -------------------------------------------------------------------


def test_the_holder_unnamed_in_its_tree_writes_inside_its_globs_only(proj):
    tree = _claim(proj, "L-1", "lane-a")
    ok = _hook(proj, tree, "Write", {"file_path": str(tree / "L-1/a")})
    assert _allowed(ok), ok
    why = _denied(_hook(proj, tree, "Write", {"file_path": str(tree / "L-2/a")})[1])
    assert "lane lane-a" in why and "outside the item's lease globs" in why, why


def test_another_owner_is_refused_in_the_lanes_tree(proj):
    tree = _claim(proj, "L-1", "lane-a")
    target = {"file_path": str(tree / "L-1/a")}
    for named, env in ((("--agent", "lane-z"), None), ((), {"DDFLOW_AGENT": "lane-z"})):
        why = _denied(_hook(proj, tree, "Write", target, *named, env=env)[1])
        assert "lane lane-z holds no live lease" in why, (named, env, why)


def test_a_caller_with_no_identity_and_no_lease_is_refused(proj):
    _claim(proj, "L-1", "lane-a")
    why = _denied(_hook(proj, proj, "Write", {"file_path": str(proj / "L-1/a")})[1])
    assert "holds no live lease" in why and "lane-a" not in why, why


def test_a_declared_alias_is_judged_as_its_holder(proj):
    tree = _claim(proj, "L-1", "lane-a")
    assert declare(proj, "L-1", "nick", by="lane-a") == (True, "")
    named = ("--agent", "nick")
    ok = _hook(proj, tree, "Write", {"file_path": str(tree / "L-1/a")}, *named)
    assert _allowed(ok), ok
    why = _denied(_hook(proj, tree, "Write", {"file_path": str(tree / "L-2/a")}, *named)[1])
    assert "lane lane-a" in why, why


@pytest.mark.parametrize("where", ["primary", "lane"])
def test_a_refused_command_is_recorded_under_the_callers_identity(proj, where):
    tree = _claim(proj, "L-1", "lane-a")
    me = json.loads(_run(proj, proj, "--json", "identify")[1])
    mine = me.get("agent") or me.get("id")
    cwd, want = (tree, "lane-a") if where == "lane" else (proj, mine)
    code, out, err, reads, folds = _hook(proj, cwd, "Bash", {"command": "rm -rf x"})
    assert code == 0 and _denied(out), out + err
    notes = [
        e for e in EventLog(proj).read_all()
        if e.kind == "session.note" and "Refused" in str(e.data.get("text"))
    ]  # fmt: skip
    assert [e.agent for e in notes] == [want]
    # One read and the ONLY fold name the caller; `forbidden.record` reads, never folds, the log
    # to find the session. A second identity load would be a second fold.
    assert (reads, folds) == (2, 1)


def test_a_lease_released_while_the_caller_was_named_is_seen_by_the_command(proj):
    """What another lane appends after the identity's read reaches the command's State."""
    _claim(proj, "L-1", "lane-a")
    first = B.first_load(proj, Config.load(proj))
    held = first.items["L-1"].lease
    assert held.holder == "lane-a"
    EventLog(proj, "lane-a").append(
        "lease.released", "L-1", {"holder": "lane-a", "event": held.event}
    )
    _log, _cfg, st = B._load(proj, "")
    assert st is first, "the held load was brought forward, not loaded again"
    assert st.items["L-1"].lease is None
    assert st.last_lamport == fold(EventLog(proj).read_all(), strict=False).last_lamport


def test_a_load_handed_on_is_used_once(proj):
    cfg = Config.load(proj)
    first = B.first_load(proj, cfg)
    kept = B._FIRST.get()  # what a copied context would still hold
    assert B._load(proj, "")[2] is first
    B._FIRST.set(kept)
    assert B._load(proj, "")[2] is not first


# -- the caller not named yet --------------------------------------------------------------


def _pre_tool_ctx(repo: Path) -> Ctx:
    words = ["--repo", str(repo), "hooks", "run", "pre_tool", "--harness", "claude"]
    return Ctx(build_parser().parse_args(words))


def test_two_unnamed_contexts_of_one_process_never_share_a_name(proj, monkeypatch):
    """Two pre-tool callers in two lanes, resolved in either order: each is its own lane."""
    trees = {
        lane: _claim(proj, item, lane) for item, lane in (("L-1", "lane-a"), ("L-2", "lane-b"))
    }
    a, b = _pre_tool_ctx(proj), _pre_tool_ctx(proj)
    assert a.unnamed and b.unnamed
    monkeypatch.chdir(trees["lane-a"])
    assert a.identity == ("lane-a", "tree")
    assert b.unnamed
    monkeypatch.chdir(trees["lane-b"])
    assert b.identity == ("lane-b", "tree") and b.log.agent_id == "lane-b"
    assert a.log.agent_id == "lane-a"


def test_an_identity_that_cannot_be_resolved_does_not_fail_an_append(proj, monkeypatch):
    """The stamping counter asks an unnamed caller's name inside the append hook."""
    monkeypatch.chdir(proj)
    ctx = _pre_tool_ctx(proj)

    def broken(*_a, **_k):
        raise ValueError("no identity")

    monkeypatch.setattr(ID, "_aliased", broken)
    with own_appends(ctx.log.root, appender(ctx.log), counts=lambda _e: True) as seen:
        ev = EventLog(proj, "x").append(
            "session.note", "s", {"text": "t", "item": "", "source": "t"}
        )
    assert ev.id in {e.id for e in EventLog(proj).read_all()}
    assert seen == [0]
