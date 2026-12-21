"""PIN-request-evidence: a `pins regenerate` approval request is not blind.

The request carries the work item the agent holds, the diffstat and the first changed lines of
what the regeneration WOULD write (computed in a scratch copy, before anything is filed), and the
agent's reason through a dedicated `--why` option (the top-level `--reason` is the version-skew
reason and absorbed it: B247e3119b1). The approval stays bound to the state, not to this text.
Also: `pins regenerate --only NAME` needs no positional `regenerate` (B46ec2dd418)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from pins_previewer_support import FakePreviewer

from ddflow.api import pin_files as PF
from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP
from ddflow.services import pins_evidence as PE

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


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)  # a recipe refuses to run under it


@pytest.fixture
def proj(repo: Path) -> Path:
    run_cli(repo, "init")
    (repo / "gen.py").write_text(GEN)
    (repo / "knobs.txt").write_text("a\n")
    (repo / ".ddflow" / "pins.toml").write_text(RECIPES)
    (repo / "pin.txt").write_text("1 knobs\n- a\n")
    for args in (("add", "-A"), ("commit", "-qm", "base")):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "t.py")
    code, _o, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="bot")
    assert code == 0, err
    (repo / "knobs.txt").write_text("a\nb\nc\n")  # the pin is stale: regen would add two lines
    return repo


def _text(repo: Path, ask_id: str) -> str:
    return asks_of(fold(EventLog(repo, "probe").read_all(), strict=False))[ask_id]["text"]


def _request(repo: Path, *extra: str) -> str:
    code, out, err = run_cli(
        repo, "pins", "regenerate", "--only", "demo", "--approval", "request", *extra, agent="bot"
    )
    assert code == 3, out + err
    ids = [w for w in (out + err).replace(".", " ").split() if w.startswith("Q")]
    assert ids, out + err
    return _text(repo, ids[0].strip("`,:'\""))


def test_the_request_shows_item_diffstat_changed_lines_and_reason(proj):
    text = _request(proj, "--why", "knobs b and c were added by my task")
    assert "(the agent's own claim): T1" in text
    assert "no record of item" not in text  # the recipe name is not an item
    assert "pin.txt" in text and "+3 -1" in text  # the diffstat: 3 lines added, 1 removed
    assert "+3 knobs" in text and "+- b" in text and "+- c" in text and "-1 knobs" in text
    assert "knobs b and c were added by my task" in text
    assert "(none given)" not in text


def test_why_is_the_dedicated_option_the_top_level_reason_does_not_reach_it(proj):
    # the old route: `--reason` is the skew reason and never reaches the request
    text = _request(proj)
    assert "(none given)" in text
    assert "(the agent's own claim): T1" in text  # evidence needs no reason


def test_the_request_is_still_bound_to_the_state_not_to_the_evidence(proj):
    one = _request(proj, "--why", "first words")
    cfg = Config.load(proj)
    state = fold(EventLog(proj, "probe").read_all(), strict=False)
    rows = [r for r in asks_of(state).values() if r["verb"] == "pins.regenerate"]
    assert len(rows) == 1 and "first words" in one
    # the same command with other words is the SAME request (the reason is not in the digest)
    again = _request(proj, "--why", "other words")
    rows = [
        r
        for r in asks_of(fold(EventLog(proj, "probe").read_all(), strict=False)).values()
        if r["verb"] == "pins.regenerate"
    ]
    assert len(rows) == 1 and cfg is not None and "first words" in again


def test_only_without_the_document_word_regenerates(proj):
    code, out, err = run_cli(proj, "pins", "--only", "demo", "--check", agent="bot")
    assert code == 1, out + err  # stale: the check ran (no argparse usage error)
    assert "demo" in out + err and "usage:" not in out + err


def test_a_bare_pins_names_what_is_missing(proj):
    code, out, err = run_cli(proj, "pins", agent="bot")
    assert code != 0 and "regenerate" in out + err


def test_the_request_uses_the_injected_preview_port(proj):
    fake = FakePreviewer([PE.FileDiff("pin.txt", 7, 2, ("+x", "-y"), "")])
    out = PF.pins_regenerate(
        proj, only="demo", agent="bot", approval="request", why="because", previewer=fake
    )
    assert out.exit == 3 and fake.calls == ["demo"]
    ask = next(
        r
        for r in asks_of(fold(EventLog(proj, "probe").read_all(), strict=False)).values()
        if r["verb"] == "pins.regenerate"
    )
    assert "pin.txt" in ask["text"] and "+7 -2" in ask["text"] and "+x" in ask["text"]
    assert "because" in ask["text"]


def test_a_preview_that_could_not_run_is_said_and_never_blocks_the_request(proj):
    fake = FakePreviewer(unavailable="the recipe timed out")
    out = PF.pins_regenerate(
        proj, only="demo", agent="bot", approval="request", why="w", previewer=fake
    )
    assert out.exit == 3
    ask = next(
        r
        for r in asks_of(fold(EventLog(proj, "probe").read_all(), strict=False)).values()
        if r["verb"] == "pins.regenerate"
    )
    assert "diff unavailable: the recipe timed out" in ask["text"]


def test_the_changed_lines_are_bounded_and_flat():
    lines = tuple(f"+line {i}" for i in range(100))
    diff = PE.FileDiff("p", 100, 0, lines, "")
    out = PE.evidence_lines(PE.Preview((diff,), ""), items=("T1",), max_lines=5, chars=40)
    shown = [ln for ln in out if "+line" in ln]
    assert len(shown) == 5 and any("95 more" in ln for ln in out)
    nasty = PE.FileDiff("p", 1, 0, ("+a\x1b[2Jb\nc" + "z" * 200,), "")
    out = PE.evidence_lines(PE.Preview((nasty,), ""), items=(), max_lines=5, chars=40)
    assert all("\x1b" not in ln and "\n" not in ln for ln in out)


def test_the_scratch_previewer_computes_the_diff_and_leaves_the_tree_alone(proj):
    cfg = Config.load(proj)
    before = (proj / "pin.txt").read_text()
    got = PE.ScratchPreviewer().preview(proj, cfg, only="demo")
    assert got.unavailable == ""
    (d,) = got.diffs
    assert (d.path, d.added, d.removed) == ("pin.txt", 3, 1)
    assert (proj / "pin.txt").read_text() == before  # nothing was written here
    assert not list(proj.glob("**/ddflow-preview-*"))


@pytest.mark.parametrize("make", [lambda proj: PE.ScratchPreviewer(), lambda proj: FakePreviewer()])
def test_every_previewer_answers_with_a_preview(proj, make):
    got = make(proj).preview(proj, Config.load(proj), only="demo")
    assert isinstance(got, PE.Preview) and isinstance(got.unavailable, str)


def test_an_unreadable_pin_file_makes_the_preview_unavailable_not_empty(proj, monkeypatch):
    real = Path.read_bytes

    def broken(self):
        if self.name == "pin.txt" and "ddflow-preview" not in str(self):
            raise PermissionError("denied")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", broken)
    got = PE.ScratchPreviewer().preview(proj, Config.load(proj), only="demo")
    assert "pin.txt" in got.unavailable and not got.diffs


def test_the_line_budget_is_shared_fairly_so_every_changed_file_shows_real_lines():
    big = PE.FileDiff("golden/a.ambr", 100, 0, tuple(f"+a{i}" for i in range(100)), "")
    mid = PE.FileDiff("golden/b.ambr", 0, 50, tuple(f"-b{i}" for i in range(50)), "")
    one = PE.FileDiff("default.toml", 2, 0, ("+x = 1", "+y = 2"), "")
    out = PE.evidence_lines(PE.Preview((big, mid, one), ""), items=(), max_lines=9, chars=60)
    shown = [ln.strip() for ln in out if ln.strip()[:2] in ("+a", "-b", "+x", "+y")]
    assert len(shown) <= 9  # still bounded overall by the knob
    assert sum(ln.startswith("+a") for ln in shown) >= 3
    assert sum(ln.startswith("-b") for ln in shown) >= 3
    assert {"+x = 1", "+y = 2"} <= set(shown)  # a short file shows all of its lines
    assert any("more changed lines" in ln for ln in out)


def test_more_files_than_budget_says_which_files_got_no_lines():
    diffs = tuple(PE.FileDiff(f"f{i}", 1, 0, (f"+l{i}",), "") for i in range(6))
    out = PE.evidence_lines(PE.Preview(diffs, ""), items=(), max_lines=3, chars=60)
    assert sum(ln.strip().startswith("+l") for ln in out) == 3
    assert any("not quoted" in ln for ln in out)


def test_a_line_that_starts_with_the_diff_markers_is_still_counted():
    d = PE.diff_text("p", b"--before\n++x\n", b"--after\n++x\n")
    assert (d.added, d.removed) == (1, 1)
    assert d.lines == ("---before", "+--after")


def test_a_pin_that_is_a_symlink_is_never_written_through(proj, tmp_path):
    outside = tmp_path / "elsewhere.txt"
    outside.write_text("untouched\n")
    (proj / "pin.txt").unlink()
    (proj / "pin.txt").symlink_to(outside)
    subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
    PE.ScratchPreviewer().preview(proj, Config.load(proj), only="demo")
    assert outside.read_text() == "untouched\n"  # the real target was not regenerated through


def test_pins_with_neither_a_document_nor_an_option_is_refused_on_every_surface():
    from ddflow.api import operations as OPS

    out = OPS.pins_no_document()
    assert out.exit == 1 and "regenerate" in out.reason


def test_the_listed_files_are_bounded_too():
    many = tuple(PE.FileDiff(f"f{i}", 1, 0, (), "binary") for i in range(10_000))
    out = PE.evidence_lines(PE.Preview(many, ""), items=(), max_lines=0, chars=60)
    assert len(out) < 40 and any("more changed file(s) not listed" in ln for ln in out)


def test_an_edited_recipes_file_is_not_run_before_a_person_decides(proj):
    path = proj / ".ddflow" / "pins.toml"
    path.write_text(path.read_text() + "\n# edited by the agent\n")
    fake = FakePreviewer([PE.FileDiff("pin.txt", 1, 0, ("+x",), "")])
    out = PF.pins_regenerate(
        proj, only="demo", agent="bot", approval="request", why="w", previewer=fake
    )
    assert out.exit == 3 and fake.calls == []  # the previewer (which runs commands) was not asked
    ask = next(
        r
        for r in asks_of(fold(EventLog(proj, "probe").read_all(), strict=False)).values()
        if r["verb"] == "pins.regenerate"
    )
    assert "diff unavailable" in ask["text"] and "not run before a person" in ask["text"]


def test_why_reaches_the_requests_of_refresh_main(proj):
    out = PF.pins_regenerate(
        proj,
        only="demo",
        verb="refresh-main",
        agent="bot",
        approval="request",
        why="refresh words",
        previewer=FakePreviewer(),
    )
    assert out.exit != 0
    texts = [
        r["text"]
        for r in asks_of(fold(EventLog(proj, "probe").read_all(), strict=False)).values()
        if r["verb"] == "pins.regenerate"
    ]
    assert texts and all("refresh words" in t for t in texts)


def test_the_mcp_call_passes_all_with_no_document(proj):
    from ddflow.surfaces.declared.cadence import COMMANDS

    cmd = next(c for c in COMMANDS if c.tool == "ddflow_pins")
    seen = {}

    def spy(repo, **kw):
        seen.update(kw)
        return PF.O.ok("pins")

    from ddflow.api import operations as OPS

    real = OPS.pins_regenerate
    OPS.pins_regenerate = spy
    try:
        cmd.call(proj, {"all": True, "approval": "request"}, "bot")
    finally:
        OPS.pins_regenerate = real
    assert seen.get("all_pins") is True and seen.get("verb") == "regenerate"


@pytest.mark.parametrize("old,new", [(b"value", b"value\n"), (b"value\n", b"value")])
def test_a_change_of_only_the_final_newline_is_shown(old, new):
    d = PE.diff_text("p", old, new)
    assert (d.added, d.removed) == (1, 1)
    assert any("no newline at end of file" in ln for ln in d.lines)


def test_no_temp_directory_makes_the_preview_unavailable_not_an_exception(proj, monkeypatch):
    def boom(*a, **k):
        raise PermissionError("no space")

    monkeypatch.setattr(PE.fsio, "TemporaryDirectory", boom)
    got = PE.ScratchPreviewer().preview(proj, Config.load(proj), only="demo")
    assert "no space" in got.unavailable


def test_the_preview_run_carries_the_callers_lease_heartbeat(proj, monkeypatch):
    seen = {}
    real = PE.PN.regenerate

    def spy(repo, cfg, **kw):
        seen.update(kw)
        return real(repo, cfg, **kw)

    monkeypatch.setattr(PE.PN, "regenerate", spy)
    beat = (lambda: None, 1.0)
    PE.ScratchPreviewer().preview(proj, Config.load(proj), only="demo", tick=beat)
    assert seen["tick"] is beat


def test_the_request_path_gives_the_previewer_a_tick(proj):
    got = {}

    class Spy(FakePreviewer):
        def preview(self, repo, cfg, **kw):
            got.update(kw)
            return super().preview(repo, cfg, **kw)

    PF.pins_regenerate(proj, only="demo", agent="bot", approval="request", previewer=Spy())
    assert got.get("tick") is not None and callable(got["tick"][0])  # bot holds T1


def test_the_preview_runs_the_recipes_that_were_checked(proj):
    got = {}

    class Spy(FakePreviewer):
        def preview(self, repo, cfg, **kw):
            got.update(kw)
            return super().preview(repo, cfg, **kw)

    PF.pins_regenerate(proj, only="demo", agent="bot", approval="request", previewer=Spy())
    assert [r.name for r in got["recipes"]] == ["demo"]  # the trusted objects, not a reload


def test_the_scratch_tree_keeps_the_config_a_recipe_reads(proj):
    gen = proj / "gen.py"
    gen.write_text(
        gen.read_text().replace(
            "knobs = sorted", 'assert Path(".ddflow/config.toml").exists()\nknobs = sorted'
        )
    )
    subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(proj), "commit", "-qm", "gen reads config"], check=True)
    got = PE.ScratchPreviewer().preview(proj, Config.load(proj), only="demo")
    assert got.unavailable == "" and got.diffs


def test_why_survives_the_top_level_reason_given_beside_it(proj):
    text = _request(proj, "--why", "dedicated words", "--reason", "version skew words")
    assert "dedicated words" in text and "version skew words" not in text


def test_bidirectional_controls_never_reach_the_request():
    d = PE.FileDiff("a\u202etxt", 1, 0, ("+x\u2066y\u2069z",), "")
    out = PE.evidence_lines(PE.Preview((d,), ""), items=("T\u202e1",), max_lines=5, chars=60)
    assert all(ch not in ln for ln in out for ch in "\u202e\u2066\u2069")


def test_a_selected_set_previews_only_the_recipes_it_can_regenerate(proj):
    got = {}

    class Spy(FakePreviewer):
        def preview(self, repo, cfg, **kw):
            got.update(kw)
            return super().preview(repo, cfg, **kw)

    stale = 'check = ["{python}", "-c", "import sys; sys.exit(1)"]\nregen = ["{python}", "-c", "pass"]\n'
    extra = "".join(
        f'\n[[pin]]\nname = "{n}"\nfiles = ["{n}.txt"]\n{stale}' for n in ("other", "third")
    )
    (proj / ".ddflow" / "pins.toml").write_text(RECIPES + extra)
    subprocess.run(["git", "-C", str(proj), "commit", "-qam", "three pins"], check=True)
    PF.pins_regenerate(proj, only="demo,other", agent="bot", approval="request", previewer=Spy())
    assert got and {r.name for r in got["recipes"]} == {"demo", "other"}  # never "third"
