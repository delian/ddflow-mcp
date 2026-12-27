"""`ddflow pins refresh-main`: one lane owns the refresh of main's stale pins (PIN-refresh-main).

Four pin recipes go stale together when main moves. Every lane that met them re-recorded
them (and asked for an approval each), so the same drift was recorded many times. The refresh
is one owner's job: `pins refresh-main` takes a machine-local owner record, re-records what is
stale, and releases it; a second caller is refused and told who owns it; and the ci pins
precheck names a pin stale on main as main's, owned by that lane, apart from a pin this item
itself made stale."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import marked_ancestors_seam as seam
import pytest

import ddflow
from ddflow.config import Config
from ddflow.services import pins_refresh_main as PRM
from ddflow.services.ci import runner
from ddflow.services.identity import HARNESS_MARKERS

SRC = str(Path(ddflow.__file__).resolve().parent.parent)

GEN = """\
import sys
from pathlib import Path

name = sys.argv[1]
want = "".join(f"{k}\\n" for k in sorted(Path("knobs.txt").read_text().split()))
pin = Path(f"{name}.txt")
if "--check" in sys.argv:
    sys.exit(0 if pin.exists() and pin.read_text() == want else 1)
pin.write_text(want)
"""

NAMES = ("golden", "schemas", "transcript", "knowledge")
RECIPES = "".join(
    f"""
[[pin]]
name = "{n}"
files = ["{n}.txt"]
check = ["{{python}}", "gen.py", "{n}", "--check"]
regen = ["{{python}}", "gen.py", "{n}"]
"""
    for n in NAMES
)


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return done.stdout


def cli(repo: Path, *args: str, agent: str = "") -> subprocess.CompletedProcess:
    """ddflow as a person (no harness marker, no agent id), or as the lane ``agent``."""
    env = {**os.environ, "PYTHONPATH": seam.pythonpath(SRC)}
    env.pop("DDFLOW_AGENT", None)
    env.pop("PYTEST_XDIST_WORKER", None)  # a regeneration refuses to run under xdist
    if not agent:
        for var in HARNESS_MARKERS:
            env.pop(var, None)
    argv = [sys.executable, "-m", "ddflow", "--repo", str(repo)]
    if agent:
        argv += ["--agent", agent]
    return subprocess.run([*argv, *args], capture_output=True, text=True, env=env, cwd=repo)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    for k, v in (("user.email", "t@e.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
        git(r, "config", k, v)
    (r / "gen.py").write_text(GEN)
    (r / "knobs.txt").write_text("a\n")
    (r / ".ddflow").mkdir()
    (r / ".ddflow" / "pins.toml").write_text(RECIPES)
    (r / ".gitignore").write_text("__pycache__/\n.ddflow/local/\n")
    (r / ".gitattributes").write_text(".ddflow/events/*.jsonl merge=union\n")
    for n in NAMES:
        (r / f"{n}.txt").write_text("a\n")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "base")
    return r


def _main_moves(repo: Path) -> None:
    """Main gains a knob: every one of the four pins is now stale on main."""
    (repo / "knobs.txt").write_text("a\nb\n")
    git(repo, "commit", "-qam", "main moved")


def _stale(repo: Path) -> list[str]:
    done = cli(repo, "pins", "regenerate", "--check", "--json")
    rows = json.loads(done.stdout).get("pins", [])
    return sorted(p["name"] for p in rows if p["stale"])


def test_one_refresh_fixes_all_four_stale_pins(repo: Path):
    _main_moves(repo)
    assert _stale(repo) == sorted(NAMES)
    done = cli(repo, "pins", "refresh-main")
    assert done.returncode == 0, done.stdout + done.stderr
    for n in NAMES:
        assert (repo / f"{n}.txt").read_text() == "a\nb\n"
        assert n in done.stdout  # the refresh records which pins it fixed
    assert _stale(repo) == []


def test_the_owner_is_released_when_the_refresh_ends(repo: Path):
    _main_moves(repo)
    assert cli(repo, "pins", "refresh-main").returncode == 0
    assert PRM.read(repo, Config.load(repo)) is None


def test_a_second_caller_is_refused_and_told_the_owner(repo: Path):
    _main_moves(repo)
    cfg = Config.load(repo)
    held = PRM.acquire(repo, cfg, owner="lane-a", base="main", sha="abc123")
    assert held.ok
    second = cli(repo, "pins", "refresh-main", agent="lane-b")
    assert second.returncode == 3, second.stdout + second.stderr  # refused
    assert "lane-a" in second.stderr + second.stdout
    assert (repo / "golden.txt").read_text() == "a\n"  # nothing was re-recorded
    assert PRM.read(repo, cfg).owner == "lane-a"  # the owner kept it


def test_the_owner_may_come_back_to_its_own_refresh(repo: Path):
    cfg = Config.load(repo)
    assert PRM.acquire(repo, cfg, owner="lane-a", base="main", sha="s1").ok
    again = PRM.acquire(repo, cfg, owner="lane-a", base="main", sha="s2")
    assert again.ok
    assert PRM.read(repo, cfg).sha == "s2"  # main moved while it waited: the record follows


def test_an_owner_that_outlived_the_ttl_is_replaced(repo: Path):
    (repo / ".ddflow" / "config.toml").write_text("[pins]\nrefresh_main_ttl_s = 5\n")
    cfg = Config.load(repo)
    assert cfg.pins.refresh_main_ttl_s == 5
    assert PRM.acquire(repo, cfg, owner="lane-a", base="main", sha="s1", now=1000.0).ok
    assert not PRM.acquire(repo, cfg, owner="lane-b", base="main", sha="s1", now=1004.0).ok
    taken = PRM.acquire(repo, cfg, owner="lane-b", base="main", sha="s1", now=1006.0)
    assert taken.ok and PRM.read(repo, cfg, now=1006.0).owner == "lane-b"


def test_nothing_stale_says_so_and_holds_no_owner(repo: Path):
    done = cli(repo, "pins", "refresh-main")
    assert done.returncode == 2, done.stdout + done.stderr  # nothing to do, never a pass
    assert PRM.read(repo, Config.load(repo)) is None


def test_an_agent_without_an_approval_is_refused_and_still_owns_the_refresh(repo: Path):
    _main_moves(repo)
    done = cli(repo, "pins", "refresh-main", agent="lane-a")
    assert done.returncode == 3, done.stdout + done.stderr  # the recipe needs a person's say
    assert (repo / "golden.txt").read_text() == "a\n"
    held = PRM.read(repo, Config.load(repo))
    assert held is not None and held.owner == "lane-a"  # it keeps the refresh while it waits
    assert held.stale == sorted(NAMES)  # and says which pins are main's


def test_the_precheck_tells_main_stale_from_item_stale(repo: Path):
    cfg = Config.load(repo)
    sha = git(repo, "rev-parse", "main").strip()
    PRM.acquire(repo, cfg, owner="lane-a", base="main", sha=sha, stale=["golden", "schemas"])
    note = PRM.precheck_note(repo, cfg, base="main", stale=["golden", "schemas", "transcript"])
    assert "stale on main" in note and "lane-a" in note
    assert "golden" in note and "schemas" in note
    assert (
        "transcript" in note.split("because of this item")[1]
    )  # the item's own drift is named apart


def test_the_precheck_note_is_empty_without_an_owner_or_for_a_moved_main(repo: Path):
    cfg = Config.load(repo)
    assert PRM.precheck_note(repo, cfg, base="main", stale=["golden"]) == ""
    assert PRM.acquire(
        repo, cfg, owner="lane-a", base="main", sha="not-the-head", stale=["golden"]
    ).ok
    assert PRM.precheck_note(repo, cfg, base="main", stale=["golden"]) == ""


def test_the_ci_precheck_message_names_the_owner(repo: Path, monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)  # a check refuses to run under xdist
    _main_moves(repo)
    cfg = Config.load(repo)
    sha = git(repo, "rev-parse", "main").strip()
    PRM.acquire(repo, cfg, owner="lane-a", base="main", sha=sha, stale=sorted(NAMES))
    reason = runner._stale_pins(repo, cfg, "main", repo=repo)
    assert "lane-a" in reason and "stale on main" in reason


def test_mcp_serves_refresh_main_as_a_document_of_ddflow_pins(repo: Path, monkeypatch):
    from ddflow.surfaces.declared.cadence import COMMANDS
    from ddflow.surfaces.mcp import TOOLS

    seen: dict = {}
    monkeypatch.setattr(
        "ddflow.api.operations.pins_regenerate", lambda r, **kw: seen.update(kw) or "ran"
    )
    cmd = next(c for c in COMMANDS if c.tool == "ddflow_pins")
    assert cmd.call(repo, {"document": "refresh-main"}, "me") == "ran"
    assert seen["verb"] == "refresh-main"  # the pins tool, not a second one
    assert "refresh-main" in cmd.description
    assert not [t for t in TOOLS if "refresh_main" in t]  # no new tool


def test_an_agent_refreshes_one_recipe_with_its_approval_and_keeps_the_rest(repo: Path):
    from test_pins_regenerate import approve

    _main_moves(repo)
    done = cli(
        repo, "pins", "refresh-main", "--only", "golden", "--approval",
        approve(repo, "golden", agent="lane-a"), agent="lane-a",
    )  # fmt: skip
    assert done.returncode == 0, done.stdout + done.stderr
    assert (repo / "golden.txt").read_text() == "a\nb\n"
    assert (repo / "schemas.txt").read_text() == "a\n"  # not asked for: still main's drift
    held = PRM.read(repo, Config.load(repo))
    assert held is not None and held.owner == "lane-a"  # stale pins remain: the owner stays


def test_the_owner_coming_back_keeps_the_stale_pins_it_recorded(repo: Path):
    cfg = Config.load(repo)
    assert PRM.acquire(repo, cfg, owner="lane-a", base="main", sha="s1", stale=["golden"]).ok
    assert PRM.acquire(repo, cfg, owner="lane-a", base="main", sha="s2").ok
    assert PRM.read(repo, cfg).stale == ["golden"]  # not erased by a re-acquire that names none


def test_a_no_op_only_does_not_keep_the_refresh(repo: Path):
    _main_moves(repo)
    (repo / ".ddflow" / "pins.toml").write_text(
        (repo / ".ddflow" / "pins.toml").read_text()
        + '\n[[pin]]\nname = "fine"\nfiles = ["fine.txt"]\n'
        'check = ["{python}", "-c", "import sys; sys.exit(0)"]\n'
        'regen = ["{python}", "-c", "pass"]\n'
    )
    git(repo, "commit", "-qam", "a current pin")
    done = cli(repo, "pins", "refresh-main", "--only", "fine")
    assert done.returncode == 2, done.stdout + done.stderr  # not stale: nothing to do
    assert PRM.read(repo, Config.load(repo)) is None  # and nobody is left holding the refresh


def test_a_record_with_a_null_owner_owns_nothing(repo: Path):
    path = repo / PRM.FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"owner": None, "base": "main", "sha": "abc", "started": 9e12, "ttl_s": 3600})
    )
    assert PRM.read(repo, Config.load(repo)) is None


def test_a_record_with_a_null_stale_list_is_read_as_no_stale_pins(repo: Path):
    cfg = Config.load(repo)
    path = repo / PRM.FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "owner": "lane-a",
                "base": "main",
                "sha": "s1",
                "started": 9e12,
                "ttl_s": 3600,
                "stale": None,
            }
        )
    )
    assert PRM.acquire(repo, cfg, owner="lane-a", base="main", sha="s2").ok
    assert PRM.read(repo, cfg).stale == []


def test_a_no_op_only_by_the_current_owner_keeps_its_refresh(repo: Path):
    _main_moves(repo)
    (repo / ".ddflow" / "pins.toml").write_text(
        (repo / ".ddflow" / "pins.toml").read_text()
        + '\n[[pin]]\nname = "fine"\nfiles = ["fine.txt"]\n'
        'check = ["{python}", "-c", "import sys; sys.exit(0)"]\n'
        'regen = ["{python}", "-c", "pass"]\n'
    )
    git(repo, "commit", "-qam", "a current pin")
    # the CLI as `lane-a` resolves to the same identity the record is held under
    assert cli(repo, "pins", "refresh-main", agent="lane-a").returncode == 3  # waits for approval
    assert PRM.read(repo, Config.load(repo)).owner == "lane-a"
    done = cli(repo, "pins", "refresh-main", "--only", "fine", agent="lane-a")
    assert done.returncode == 2, done.stdout + done.stderr
    assert PRM.read(repo, Config.load(repo)).owner == "lane-a"  # the call that waits still owns it


def test_an_unresolvable_base_takes_no_owner_record(repo: Path, monkeypatch):
    from ddflow.api import pin_files as PF

    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.setattr(PF.W, "rev", lambda *_a, **_k: "")
    out = PF.pins_regenerate(repo, verb="refresh-main", start=repo, agent="lane-a")
    assert out.exit == 1 and "cannot resolve" in out.reason
    assert PRM.read(repo, Config.load(repo)) is None


def test_a_blind_caller_is_still_told_the_owner(repo: Path, monkeypatch):
    from ddflow.api import pin_files as PF

    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    cfg = Config.load(repo)
    assert PRM.acquire(repo, cfg, owner="lane-a", base="main", sha="s1").ok
    monkeypatch.setattr(PF.W, "rev", lambda *_a, **_k: "")
    out = PF.pins_regenerate(repo, verb="refresh-main", start=repo, agent="lane-b")
    assert (
        out.exit == 3 and "lane-a" in out.reason
    )  # refused naming the owner, not "cannot resolve"


def test_acquire_says_whether_the_caller_already_held_the_refresh(repo: Path):
    cfg = Config.load(repo)
    assert not PRM.acquire(repo, cfg, owner="lane-a", base="main", sha="s1").returning
    assert PRM.acquire(repo, cfg, owner="lane-a", base="main", sha="s2").returning
