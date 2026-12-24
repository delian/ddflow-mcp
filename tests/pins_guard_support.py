"""The project, the tree and the steps the behavioural-pin guard tests share (Bb63b008bba)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git

from ddflow import api
from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import actors as A
from ddflow.services import approval as AP
from ddflow.services.ask import engine as E

#: The pin is what `code.txt` says, line by line, with a header: a "snapshot" of behaviour.
GEN = """\
import sys
from pathlib import Path

want = "".join(f"out: {ln}\\n" for ln in Path("code.txt").read_text().splitlines())
pin = Path("snap.txt")
if "--check" in sys.argv:
    sys.exit(0 if pin.exists() and pin.read_text() == want else 1)
pin.write_text(want)
"""

RECIPES = """\
[[pin]]
name = "golden-snapshots"
files = ["snap.txt"]
check = ["{python}", "gen.py", "--check"]
regen = ["{python}", "gen.py"]
"""

LINES = [f"line {n}" for n in range(12)]


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)


def _commit(tree: Path, message: str) -> None:
    git(tree, "add", "-A")
    git(tree, "commit", "-qm", message)


def _code(tree: Path, lines: list[str]) -> None:
    (tree / "code.txt").write_text("\n".join(lines) + "\n")


def _bypass(tree: Path) -> None:
    """What `DDFLOW_UPDATE_GOLDEN=1 pytest` does: the pin is re-recorded, ddflow is not asked."""
    subprocess.run([sys.executable, "gen.py"], cwd=tree, check=True)


@pytest.fixture
def proj(repo: Path) -> Path:
    run_cli(repo, "init")
    (repo / "gen.py").write_text(GEN)
    (repo / ".ddflow" / "pins.toml").write_text(RECIPES)
    _code(repo, LINES)
    _bypass(repo)
    _commit(repo, "base")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "code.txt")
    return repo


@pytest.fixture
def tree(proj: Path) -> Path:
    code, out, err = run_cli(proj, "--json", "claim", "T1", agent="bot")
    assert code == 0, out + err
    return Path(json.loads(out)["worktree"])


def _regenerate(tree: Path, *args: str, agent: str = "bot"):
    return run_cli(tree, "pins", "regenerate", "--only", "golden-snapshots", *args, agent=agent)


def _approved(proj: Path, tree: Path) -> str:
    """The whole route: the agent files the request, a person answers, the agent re-runs."""
    code, out, err = _regenerate(tree, "--approval", "request")
    assert code == 3, out + err
    log = EventLog(proj, "bot")
    rows = asks_of(fold(log.read_all(), strict=False))
    (aid,) = [k for k, r in rows.items() if r["verb"] == "pins.regenerate" and not r["used"]]
    cfg = Config.load(proj)
    E.answer(
        log, cfg, aid, "approved", actor=A.resolve_actor(cfg, "me"), digest=rows[aid]["digest"]
    )
    code, out, err = _regenerate(tree, "--approval", aid)
    assert code == 0, out + err
    return aid


def _events(proj: Path) -> list:
    """The re-recordings on record (a request's own `proved = shown` entry is none)."""
    found = [e for e in EventLog(proj, "probe").read_all() if e.kind == "pins.regenerated"]
    return [e for e in found if e.data["proved"] != "shown"]


def _merge(proj: Path):
    return api.merge_item(proj, "T1", agent="bot")


def _main_moves(proj: Path) -> None:
    _code(proj, ["changed on main", *LINES[1:]])
    _bypass(proj)
    _commit(proj, "main's own pin")


def _fast_forward(proj: Path, tree: Path) -> str:
    git(proj, "merge", "-q", "--ff-only", git(tree, "rev-parse", "--abbrev-ref", "HEAD"))
    return _blockers(proj)


def _blockers(proj: Path) -> str:
    """What stops the completion (never a warning): other gates of the fixture are open too."""
    out = api.complete(proj, "T1", check=True, agent="bot")
    assert out.exit == 1, out
    return " ".join(out.data["blockers"])
