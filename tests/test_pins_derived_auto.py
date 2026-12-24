"""PIN-derived-auto: a DERIVED pin (generator output) re-records without an approval.

`[pins].derived` names the pins that can only reflect code; an agent's `pins regenerate` re-records
a stale one with no approval, proves it with the recipe's own `check`, refuses a region edited by
hand, undoes a run that changed text outside the generated region, and records `pins.regenerated`.
A behavioural pin (or one in neither list) still asks."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP
from ddflow.services import pins_derived as PD

GEN = """\
import sys
from pathlib import Path
from ddflow.core.digest import content_digest

knobs = sorted(Path("knobs.txt").read_text().split())
body = "".join(f"- {k}\\n" for k in knobs).rstrip("\\n")
block = f"<!-- ddflow:begin demo/knobs sha={content_digest(body, length=12)} -->\\n{body}\\n<!-- ddflow:end demo/knobs -->"
doc = Path("doc.md")
mode = Path("mode.txt").read_text().strip() if Path("mode.txt").exists() else ""
text = doc.read_text()
start, end = text.index("<!-- ddflow:begin"), text.index("<!-- ddflow:end demo/knobs -->") + len("<!-- ddflow:end demo/knobs -->")
new = text[:start] + block + text[end:]
if mode == "leak":
    if "stray line" not in new:
        new += "\\nstray line outside the region\\n"
if mode == "wrong":
    new = new.replace("- a", "- WRONG")
if "--check" in sys.argv:
    sys.exit(0 if text == new and mode != "wrong" else 1)
doc.write_text(new)
"""

SNAP_GEN = """\
import sys
from pathlib import Path

want = "snap:" + Path("knobs.txt").read_text()
pin = Path("snap.txt")
if "--check" in sys.argv:
    sys.exit(0 if pin.exists() and pin.read_text() == want else 1)
pin.write_text(want)
"""

RECIPES = """\
[[pin]]
name = "readme-demo"
files = ["doc.md"]
check = ["{python}", "gen.py", "--check"]
regen = ["{python}", "gen.py"]

[[pin]]
name = "golden-snapshots"
files = ["snap.txt"]
check = ["{python}", "snap_gen.py", "--check"]
regen = ["{python}", "snap_gen.py"]
"""

DOC = "# Title\n\nhand-written intro\n\n{region}\n\nhand-written outro\n"


def _doc(knobs: str) -> str:
    body = "".join(f"- {k}\n" for k in sorted(knobs.split())).rstrip("\n")
    from ddflow.core.digest import content_digest

    block = (
        f"<!-- ddflow:begin demo/knobs sha={content_digest(body, length=12)} -->\n{body}\n"
        "<!-- ddflow:end demo/knobs -->"
    )
    return DOC.format(region=block)


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)


@pytest.fixture
def proj(repo: Path) -> Path:
    run_cli(repo, "init")
    (repo / "gen.py").write_text(GEN)
    (repo / "snap_gen.py").write_text(SNAP_GEN)
    (repo / "knobs.txt").write_text("a\n")
    (repo / ".ddflow" / "pins.toml").write_text(RECIPES)
    (repo / "doc.md").write_text(_doc("a"))
    (repo / "snap.txt").write_text("snap:a\n")
    for args in (("add", "-A"), ("commit", "-qm", "base")):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "t.py")
    code, _o, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="bot")
    assert code == 0, err
    (repo / "knobs.txt").write_text("a\nb\n")  # both pins are stale now
    return repo


def _state(repo: Path):
    return fold(EventLog(repo, "probe").read_all(), strict=False)


def _events(repo: Path, kind: str):
    found = [e for e in EventLog(repo, "probe").read_all() if e.kind == kind]
    return [e for e in found if e.data.get("proved") != "shown"]  # what a request showed


def _asks(repo: Path):
    return [r for r in asks_of(_state(repo)).values() if r["verb"] == "pins.regenerate"]


def test_a_stale_derived_pin_re_records_with_no_approval_and_leaves_an_event(proj):
    code, out, err = run_cli(proj, "pins", "regenerate", "--only", "readme-demo", agent="bot")
    assert code == 0, out + err
    text = (proj / "doc.md").read_text()
    assert "- b" in text and text.startswith("# Title") and "hand-written outro" in text
    assert _asks(proj) == []  # no request was filed
    (ev,) = _events(proj, "pins.regenerated")
    assert ev.data["recipes"] == ["readme-demo"] and ev.data["proved"] == "check"
    assert ev.data["files"] == ["doc.md"] and ev.subject == "T1"
    # and the recipe's own check accepts it
    code, out, err = run_cli(
        proj, "pins", "regenerate", "--check", "--only", "readme-demo", agent="bot"
    )
    assert code == 0, out + err


def test_a_hand_edited_generated_region_is_refused_and_left_alone(proj):
    edited = (proj / "doc.md").read_text().replace("- a", "- a HAND EDIT")
    (proj / "doc.md").write_text(edited)
    code, out, err = run_cli(proj, "pins", "regenerate", "--only", "readme-demo", agent="bot")
    assert code == 3 and "edited by hand" in out + err
    assert (proj / "doc.md").read_text() == edited
    assert _events(proj, "pins.regenerated") == []


def test_a_behavioural_pin_still_asks_a_person(proj):
    code, out, err = run_cli(proj, "pins", "regenerate", "--only", "golden-snapshots", agent="bot")
    assert code == 3 and "approval" in (out + err).lower()
    assert (proj / "snap.txt").read_text() == "snap:a\n"
    assert len(_asks(proj)) == 1
    assert _events(proj, "pins.regenerated") == []


def test_a_derived_run_that_changes_text_outside_the_region_is_undone(proj):
    (proj / "mode.txt").write_text("leak")
    before = (proj / "doc.md").read_text()
    code, out, err = run_cli(proj, "pins", "regenerate", "--only", "readme-demo", agent="bot")
    assert code == 1 and "outside the generated region" in out + err
    assert (proj / "doc.md").read_text() == before
    assert _events(proj, "pins.regenerated") == []


def test_output_the_recipes_own_check_rejects_is_undone(proj):
    (proj / "mode.txt").write_text("wrong")
    before = (proj / "doc.md").read_text()
    code, out, err = run_cli(proj, "pins", "regenerate", "--only", "readme-demo", agent="bot")
    assert code == 1, out + err
    assert (proj / "doc.md").read_text() == before


def test_the_derived_list_is_the_operators_to_edit(proj):
    code, _o, err = run_cli(proj, "config", "pins.derived", "[]", "--local")
    assert code == 0, err
    code, _out, err = run_cli(proj, "pins", "regenerate", "--only", "readme-demo", agent="bot")
    assert code == 3  # no longer derived: it asks
    assert len(_asks(proj)) == 1


def test_a_name_in_both_lists_is_behavioural():
    assert PD.is_derived("readme-x", ["readme-*"], [])
    assert not PD.is_derived("readme-x", ["readme-*"], ["readme-x"])
    assert not PD.is_derived("golden-snapshots", ["readme-*", "default-toml"], ["golden-snapshots"])
    assert not PD.is_derived("unlisted", ["readme-*"], [])


def test_the_defaults_name_the_readme_tables_and_default_toml_derived(repo):
    cfg = Config.load(repo)
    assert PD.is_derived("readme-knobs", cfg.pins.derived, cfg.pins.behavioural)
    assert PD.is_derived("default-toml", cfg.pins.derived, cfg.pins.behavioural)
    for name in (
        "golden-snapshots",
        "setup-ops-transcript",
        "result-schemas",
        "knowledge-pin",
        "loop-transcript",
    ):
        assert not PD.is_derived(name, cfg.pins.derived, cfg.pins.behavioural)


def test_an_edited_recipes_file_gets_no_derived_route(proj):
    path = proj / ".ddflow" / "pins.toml"
    path.write_text(path.read_text() + "\n# edited by the agent\n")
    code, _out, _err = run_cli(proj, "pins", "regenerate", "--only", "readme-demo", agent="bot")
    assert code == 3  # the commands are not the trusted checkout's: a person is asked
    assert _events(proj, "pins.regenerated") == []


def test_a_count_in_the_prose_around_a_region_may_follow_the_table():
    before = {
        "d.md": b"3 knobs listed\n<!-- ddflow:begin x sha=000000000000 -->\nb\n<!-- ddflow:end x -->\n"
    }
    counted = {
        "d.md": b"4 knobs listed\n<!-- ddflow:begin x sha=111111111111 -->\nc\n<!-- ddflow:end x -->\n"
    }
    reworded = {
        "d.md": b"3 rules listed\n<!-- ddflow:begin x sha=000000000000 -->\nb\n<!-- ddflow:end x -->\n"
    }
    assert PD.outside_changed(before, counted) == []
    assert PD.outside_changed(before, reworded) == ["d.md"]


def test_a_damaged_marker_counts_as_a_hand_edit(proj):
    good = (proj / "doc.md").read_text()
    broken = good.replace("<!-- ddflow:end demo/knobs -->", "")
    (proj / "doc.md").write_text(broken)
    code, out, err = run_cli(proj, "pins", "regenerate", "--only", "readme-demo", agent="bot")
    assert code == 3 and "edited by hand" in out + err
    assert (proj / "doc.md").read_text() == broken


def test_a_begin_marker_with_changed_spacing_is_damaged():
    text = "<!--  ddflow:begin x sha=000000000000 -->\nb\n<!-- ddflow:end x -->\n"
    assert PD.hand_edited(text) == ["x"]
    assert PD.hand_edited("plain text, no regions") == []


def test_a_deleted_region_cannot_be_regenerated_into_place(proj):
    gone = "# Title\n\nhand-written intro\n\nhand-written outro\n"
    (proj / "doc.md").write_text(gone)
    code, out, err = run_cli(proj, "pins", "regenerate", "--only", "readme-demo", agent="bot")
    assert code != 0, out + err  # the generator needs its markers
    assert (proj / "doc.md").read_text() == gone
    assert _events(proj, "pins.regenerated") == []


def test_deleting_a_document_that_holds_a_region_is_a_change_outside_it():
    doc = b"intro\n<!-- ddflow:begin x sha=000000000000 -->\nb\n<!-- ddflow:end x -->\n"
    assert PD.outside_changed({"d.md": doc}, {}) == ["d.md"]
    assert PD.outside_changed({"d.txt": b"all generated"}, {}) == []  # no region: may be dropped
    assert PD.outside_changed({}, {"new.md": doc}) == []  # created by the run


def test_a_restore_brings_back_deleted_children_and_removes_created_ones(tmp_path):
    from ddflow.api import pin_derived as D

    (tmp_path / "gone").mkdir()
    (tmp_path / "made.txt").write_text("new")
    (tmp_path / "kept.txt").write_text("changed")
    before = {"gone/old.txt": b"old", "kept.txt": b"orig"}
    after = {"made.txt": b"new", "kept.txt": b"changed"}
    D._restore(tmp_path, before, after)
    assert (tmp_path / "gone" / "old.txt").read_bytes() == b"old"
    assert (tmp_path / "kept.txt").read_bytes() == b"orig"
    assert not (tmp_path / "made.txt").exists()


def test_a_run_that_could_not_take_the_tree_writes_and_restores_nothing(proj):
    from ddflow.adapters.fsio import file_lock

    before = (proj / "doc.md").read_text()
    with file_lock(proj / ".git" / "ddflow-pins.lock", 0):  # another regeneration holds the tree
        code, out, err = run_cli(proj, "pins", "regenerate", "--only", "readme-demo", agent="bot")
    assert code == 2, out + err  # could not run: not a failure
    assert (proj / "doc.md").read_text() == before
    assert _events(proj, "pins.regenerated") == []
