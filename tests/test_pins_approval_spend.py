"""B91ec37faa1: `pins regenerate --approval <ID>` must not spend a single-use approval.

An operator-granted `pins.regenerate` approval is one use. `_regenerate_approval` used to run it
through `operator_gate`, which spends the use immediately, BEFORE `services.pins.regenerate`
takes the per-tree `ddflow-pins.lock`. A concurrent regeneration then refused the caller with
"another pins regeneration is running in this tree; nothing was run" — and the refusal still
burnt the single use. The spend must happen only after the lock is taken and a recipe actually
re-recorded, exactly as the standing rule's deferred spend already does (Bebbcb8261c)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import marked_ancestors_seam as seam
import pytest

from ddflow.adapters.fsio import file_lock
from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import actors as A
from ddflow.services import approval as AP
from ddflow.services import pins as PN
from ddflow.services import pins_written as PW
from ddflow.services.approvals import class_states as APCS
from ddflow.services.approvals import request as R
from ddflow.services.approvals.canon import Canon
from ddflow.services.ask import engine as E


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


GEN = """\
import sys
from pathlib import Path

knobs = sorted(Path("knobs.txt").read_text().split())
want = f"{len(knobs)} knobs\\n" + "".join(f"- {k}\\n" for k in knobs)
pin = Path("pin.txt")
if "--check" in sys.argv:
    sys.exit(0 if pin.exists() and pin.read_text() == want else 1)
pin.write_text(want)
"""

RECIPES = """\
[[pin]]
name = "demo"
files = ["pin.txt"]
check = ["{python}", "gen.py", "--check"]
regen = ["{python}", "gen.py"]
"""


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)


def ddflow_cli(repo: Path, *args: str) -> subprocess.CompletedProcess:
    """`ddflow pins regenerate ...` as the agent `t`, in a subprocess (the CLI route under test)."""
    from ddflow.services.identity import HARNESS_MARKERS

    src = str(Path(sys.modules["ddflow"].__file__).resolve().parent.parent)
    env = {**os.environ, "PYTHONPATH": seam.pythonpath(src)}
    env.pop("DDFLOW_AGENT", None)
    env.pop("PYTEST_XDIST_WORKER", None)
    for var in HARNESS_MARKERS:
        env.pop(var, None)
    argv = [sys.executable, "-m", "ddflow", "--repo", str(repo), "--agent", "t", *args]
    return subprocess.run(argv, capture_output=True, text=True, env=env, cwd=repo)


def approve(repo: Path, agent: str = "t") -> str:
    """Mint one single-use `pins.regenerate` approval bound to the pins as they stand."""
    cfg = Config.load(repo)
    log = EventLog(repo, agent)
    before = PW.snapshot(repo, [*PN.pin_files(repo, cfg), ".gitattributes"])
    canon = Canon(
        verb="pins.regenerate",
        agent=log.agent_id,
        item="",
        args={"only": ""},
        state=APCS.pins_state(before),
    )
    filed = R.file(log, cfg, fold(log.read_all(), strict=False), canon, reason="test approval")
    E.answer(log, cfg, filed.id, "approved", actor=A.resolve_actor(cfg, "me"), digest=filed.digest)
    return filed.id


def used(repo: Path, aid: str, agent: str = "t") -> int:
    row = asks_of(fold(EventLog(repo, agent).read_all(), strict=False))[aid]
    return row["used"]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@e.com")
    git(r, "config", "user.name", "T")
    (r / "gen.py").write_text(GEN)
    (r / "knobs.txt").write_text("a\n")
    (r / ".ddflow").mkdir()
    (r / ".ddflow" / "pins.toml").write_text(RECIPES)
    git(r, "add", "-A")
    git(r, "commit", "-qm", "base")
    # make the pin current, so the only thing left is to make it stale again per test
    done = ddflow_cli(r, "pins", "regenerate", "--approval", approve(r))
    assert done.returncode == 0, done.stdout + done.stderr
    git(r, "add", "-A")
    git(r, "commit", "-qm", "pin current")
    return r


def test_a_lock_refusal_does_not_spend_the_single_use(repo: Path):
    (repo / "knobs.txt").write_text("a\nb\n")  # the pin is now stale: regen would re-record it
    aid = approve(repo)  # one use, bound to the stale state
    lock = repo / ".git" / "ddflow-pins.lock"
    with file_lock(lock, 0):  # another regeneration holds the per-tree lock
        refused = ddflow_cli(repo, "pins", "regenerate", "--approval", aid)
    assert refused.returncode != 0, refused.stdout + refused.stderr
    assert "another pins regeneration is running in this tree" in refused.stdout + refused.stderr
    assert "nothing was run" in refused.stdout + refused.stderr
    # nothing re-recorded, so the single use is still available (it was not burnt by the refusal)
    assert used(repo, aid) == 0
    # the retry with the SAME unspent approval re-records and spends exactly one use
    ok = ddflow_cli(repo, "pins", "regenerate", "--approval", aid)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert (repo / "pin.txt").read_text() == "2 knobs\n- a\n- b\n"
    assert used(repo, aid) == 1
