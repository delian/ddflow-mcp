"""Bb63b008bba: a BEHAVIOURAL pin could be re-recorded with no approval by running its test with
`DDFLOW_UPDATE_GOLDEN=1` (or `pytest --snapshot-update`), and `ddflow merge` landed it: the merge
leaves pin files out of review staleness, so the approval is the only check on them.

`[merge].unapproved_pins = "refuse"` (default): the merge, and the completion of a branch landed
by hand, refuse a behavioural pin whose content no `pins regenerate` recorded. What a sync
brought from the base is not the item's; the refusal names the approved command."""

# ruff: noqa: F811  (fixtures imported from pins_guard_support)
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git
from pins_guard_support import (  # noqa: F401
    GEN,
    LINES,
    RECIPES,
    _a_person,
    _approved,
    _blockers,
    _bypass,
    _code,
    _commit,
    _events,
    _fast_forward,
    _main_moves,
    _merge,
    _regenerate,
    proj,
    tree,
)

from ddflow import api
from ddflow.api import pin_evidence as PEV
from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import actors as A
from ddflow.services.ask import engine as E


def test_a_pin_re_recorded_outside_the_approved_route_does_not_merge(proj, tree):
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work, and the pin with it")
    before = git(proj, "rev-parse", "main")
    out = _merge(proj)
    assert out.exit == 3, (out.exit, out.reason)
    assert "snap.txt" in out.reason and "nothing was merged" in out.reason
    assert "ddflow pins regenerate --only golden-snapshots --approval request" in out.reason
    assert git(proj, "show", "main:snap.txt") == git(proj, "show", f"{before}:snap.txt")


def test_the_approved_route_merges(proj, tree):
    _code(tree, [*LINES, "new"])
    _approved(proj, tree)
    _commit(tree, "work, and the approved pin")
    (ev,) = _events(proj)
    assert list(ev.data["vouched"]) == ["snap.txt"] and ev.data["proved"] == "approval"
    out = _merge(proj)
    assert out.exit == 0, out.reason


def test_a_bypassed_pin_can_still_be_approved_and_the_request_shows_its_diff(proj, tree):
    _code(tree, [*LINES, "sneaked in"])
    _bypass(tree)
    _commit(tree, "work")
    assert _merge(proj).exit == 3
    aid = _approved(proj, tree)  # the pin is current: nothing is re-recorded, its content is
    rows = asks_of(fold(EventLog(proj, "bot").read_all(), strict=False))
    assert rows[aid]["used"] == 1
    asked = [e for e in EventLog(proj, "p").read_all() if e.kind == "ask.requested"]
    assert "+out: sneaked in" in json.dumps(asked[-1].data)
    out = _merge(proj)
    assert out.exit == 0, out.reason


def test_output_the_request_did_not_show_is_not_covered(proj, tree):
    """Bae851cc682: the pin file is as it was when approved, but the code behind it moved on."""
    _code(tree, [*LINES, "shown"])
    code, out, err = _regenerate(tree, "--approval", "request")
    assert code == 3, out + err
    log, cfg = EventLog(proj, "bot"), Config.load(proj)
    ((aid, row),) = asks_of(fold(log.read_all(), strict=False)).items()
    E.answer(log, cfg, aid, "approved", actor=A.resolve_actor(cfg, "me"), digest=row["digest"])
    _code(tree, [*LINES, "never shown"])
    code, out, err = _regenerate(tree, "--approval", aid)
    assert code == 0 and "not what the approval's request showed" in out + err, out + err
    assert _events(proj) == []
    _commit(tree, "work")
    out = _merge(proj)
    assert out.exit == 3 and "snap.txt" in out.reason, out.reason


def test_an_edit_after_the_approval_is_not_covered_by_it(proj, tree):
    _code(tree, [*LINES, "new"])
    _approved(proj, tree)
    _commit(tree, "approved")
    _code(tree, [*LINES, "new", "and more"])
    _bypass(tree)
    _commit(tree, "bypassed")
    out = _merge(proj)
    assert out.exit == 3 and "snap.txt" in out.reason, out.reason


def test_a_person_re_records_without_an_approval_and_it_merges(proj, tree):
    _code(tree, [*LINES, "new"])
    code, out, err = _regenerate(tree, agent="")
    assert code == 0, out + err
    _commit(tree, "work")
    assert _events(proj)[-1].data["proved"] == "person"
    out = _merge(proj)
    assert out.exit == 0, out.reason


def test_what_a_sync_brought_from_main_is_not_blamed_on_the_item(proj, tree):
    (tree / "other.txt").write_text("x\n")
    _commit(tree, "work with no pin")
    _main_moves(proj)
    git(tree, "merge", "-q", "--no-edit", "main")
    _main_moves_again = (proj / "code.txt").read_text() + "later\n"
    (proj / "code.txt").write_text(_main_moves_again)
    _bypass(proj)
    _commit(proj, "main moves past the sync")
    out = _merge(proj)
    assert out.exit == 0, out.reason


def test_an_approved_pin_merged_cleanly_with_mains_is_covered(proj, tree):
    _code(tree, [*LINES, "new"])
    _approved(proj, tree)
    _commit(tree, "approved")
    _main_moves(proj)
    git(tree, "merge", "-q", "--no-edit", "main")
    text = (tree / "snap.txt").read_text()
    assert "changed on main" in text and "new" in text  # neither side's own content
    out = _merge(proj)
    assert out.exit == 0, out.reason


def test_an_approved_pin_rebased_onto_main_is_covered(proj, tree):
    _code(tree, [*LINES, "new"])
    _approved(proj, tree)
    _commit(tree, "approved")
    _main_moves(proj)
    git(tree, "rebase", "-q", "main")
    out = _merge(proj)
    assert out.exit == 0, out.reason


def test_a_pin_approved_after_it_was_committed_survives_a_rebase(proj, tree):
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "bypassed")
    _approved(proj, tree)
    _main_moves(proj)
    git(tree, "rebase", "-q", "main")
    out = _merge(proj)
    assert out.exit == 0, out.reason


def test_a_pin_the_merge_itself_refreshes_is_judged(proj, tree, monkeypatch):
    """`[export].refresh = merge` commits documents on the branch just before it lands."""
    from ddflow.api.lifecycle import merge_landing as ML

    (tree / "other.txt").write_text("x\n")
    _commit(tree, "work")

    def refresh(_repo, _cfg, wt):
        (wt.path / "snap.txt").write_text("refreshed at the merge\n")
        _commit(wt.path, "refresh documents")
        return {"snap.txt": "updated"}

    monkeypatch.setattr(ML, "_refresh_documents", refresh)
    out = _merge(proj)
    assert out.exit == 3 and "snap.txt" in out.reason, out.reason


def test_warn_says_what_the_merge_itself_refreshed(proj, tree, monkeypatch):
    from ddflow.api.lifecycle import merge_landing as ML

    code, _o, err = run_cli(proj, "config", "merge.unapproved_pins", "warn", "--local")
    assert code == 0, err
    (tree / "other.txt").write_text("x\n")
    _commit(tree, "work")

    def refresh(_repo, _cfg, wt):
        (wt.path / "snap.txt").write_text("refreshed at the merge\n")
        _commit(wt.path, "refresh documents")
        return {"changed": ["snap.txt"]}

    monkeypatch.setattr(ML, "_refresh_documents", refresh)
    said: list[str] = []
    out = api.merge_item(proj, "T1", agent="bot", on_progress=said.append)
    assert out.exit == 0 and any("snap.txt" in s for s in said), said


def test_a_merge_commit_that_rewrites_the_pin_itself_is_refused(proj, tree):
    _code(tree, [*LINES, "new"])
    _approved(proj, tree)
    _commit(tree, "approved")
    _main_moves(proj)
    git(tree, "merge", "-q", "--no-commit", "main")
    (tree / "snap.txt").write_text((tree / "snap.txt").read_text() + "slipped into the merge\n")
    _commit(tree, "merge main")
    out = _merge(proj)
    assert out.exit == 3 and "snap.txt" in out.reason, out.reason


def test_the_branch_cannot_reclassify_its_way_past(proj, tree):
    """Which pins are behavioural is the target's word: a branch that drops the recipe, or lists
    it as derived in its own config, changes nothing."""
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    (tree / ".ddflow" / "pins.toml").write_text(
        RECIPES.replace("golden-snapshots", "readme-x").replace("snap.txt", "else.txt")
    )
    with (tree / ".ddflow" / "config.toml").open("a") as f:
        f.write('\n[pins]\nderived = ["golden-*"]\nbehavioural = []\n')
    _commit(tree, "work")
    out = _merge(proj)
    assert out.exit == 3 and "snap.txt" in out.reason, out.reason


def test_a_deleted_pin_is_a_change_too(proj, tree):
    (tree / "snap.txt").unlink()
    _commit(tree, "no more snapshot")
    out = _merge(proj)
    assert out.exit == 3 and "snap.txt" in out.reason, out.reason


def test_a_derived_pin_needs_no_record(proj, tree):
    code, _o, err = run_cli(proj, "config", "pins.derived", '["golden-*"]', "--local")
    assert code == 0, err
    code, _o, err = run_cli(proj, "config", "pins.behavioural", "[]", "--local")
    assert code == 0, err
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    out = _merge(proj)
    assert out.exit == 0, out.reason


def test_warn_lands_it_and_says_so(proj, tree):
    code, _o, err = run_cli(proj, "config", "merge.unapproved_pins", "warn", "--local")
    assert code == 0, err
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    said: list[str] = []
    out = api.merge_item(proj, "T1", agent="bot", on_progress=said.append)
    assert out.exit == 0, out.reason
    assert any("snap.txt" in s and "ddflow pins regenerate" in s for s in said), said


def test_a_deleted_pin_file_is_approved_by_the_same_command(proj, tree):
    """A snapshot file its recipe no longer writes: the request shows the deletion."""
    (proj / ".ddflow" / "pins.toml").write_text(
        RECIPES.replace('["snap.txt"]', '["snap.txt", "old"]')
    )
    (proj / "old").mkdir()
    (proj / "old" / "gone.txt").write_text("was pinned\n")
    _commit(proj, "one more pin file")
    git(tree, "merge", "-q", "--ff-only", "main")
    git(tree, "rm", "-q", "old/gone.txt")
    _commit(tree, "drop it")
    out = _merge(proj)
    assert out.exit == 3 and "old/gone.txt" in out.reason, out.reason
    _approved(proj, tree)
    out = _merge(proj)
    assert out.exit == 0, out.reason


def test_a_committed_conflict_is_not_gits_clean_merge(proj, tree):
    # a clone without ddflow's merge driver, which would keep one side
    (proj / ".git" / "info" / "attributes").write_text("snap.txt merge=text\n")
    _code(tree, [LINES[0], "mine", *LINES[2:]])
    _approved(proj, tree)
    _commit(tree, "approved")
    _code(proj, [LINES[0], "theirs", *LINES[2:]])
    _bypass(proj)
    _commit(proj, "main's pin")
    subprocess.run(["git", "-C", str(tree), "merge", "-q", "main"], capture_output=True)
    assert "<<<<<<<" in (tree / "snap.txt").read_text()
    _commit(tree, "markers and all")
    out = _merge(proj)
    assert out.exit == 3 and "snap.txt" in out.reason, out.reason


def test_a_pin_only_the_target_guards_is_not_deleted_unseen(proj, tree):
    """The target gave the file a behavioural recipe after the fork; the branch deletes it."""
    (tree / "gen.py").unlink()  # gone with the file on the branch, so nothing re-creates it
    _commit(tree, "x")
    (proj / "late.txt").write_text("pinned\n")
    _commit(proj, "a plain file")
    git(tree, "merge", "-q", "--no-edit", "main")
    more = RECIPES.replace("golden-snapshots", "late").replace("snap.txt", "late.txt")
    (proj / ".ddflow" / "pins.toml").write_text(RECIPES + more)
    _commit(proj, "and now it is a pin")
    (tree / "late.txt").unlink()
    _commit(tree, "delete it")
    out = _merge(proj)
    assert out.exit == 3 and "late.txt" in out.reason, out.reason


def _facts(proj: Path, tree: Path) -> dict | None:
    cfg = Config.load(proj)
    only = "golden-snapshots"
    return PEV.Previews(proj, tree, cfg, only, None, lambda: None, None, "bot").facts()


def test_the_small_diff_policy_rule_counts_what_is_already_in_the_tree(proj, tree):
    """`pins_snapshot` approves a small diff: a regeneration that changes nothing must not read
    as zero lines while the approval would cover a bypassed re-recording."""
    _code(tree, [*LINES, "a", "b", "c"])
    _bypass(tree)
    assert _facts(proj, tree) == {"changed_lines": 3, "files": ["snap.txt"]}
    _commit(tree, "work")
    assert _facts(proj, tree) == {"changed_lines": 3, "files": ["snap.txt"]}


def test_a_current_pin_with_nothing_owed_spends_and_records_nothing(proj, tree):
    code, out, err = _regenerate(tree, "--approval", "request")
    assert code == 3 and "ALSO COVERED" not in out + err
    code, _o, err = _regenerate(tree, agent="")
    assert code == 0, err
    assert _events(proj) == []


def test_a_pin_changed_while_it_was_checked_is_not_vouched_for(proj, tree, monkeypatch):
    """The approval is of the content the request showed, not of what is there at the end."""
    from ddflow.api import pin_files as PF
    from ddflow.services import pins as PN

    _code(tree, [*LINES, "shown"])
    _bypass(tree)
    real = PN.regenerate

    def slow(*a, **k):
        rep = real(*a, **k)
        (tree / "snap.txt").write_text("written meanwhile\n")
        return rep

    monkeypatch.setattr(PN, "regenerate", slow)
    out = PF.pins_regenerate(proj, start=tree, only="golden-snapshots")
    assert out.exit == 0 and "not on record" in out.data["note"], out
    assert _events(proj) == []
    out = PF.pins_regenerate(proj, start=tree, only="golden-snapshots")  # now it is re-recorded
    assert out.data["pins"][0]["regenerated"] is True
    assert "not on record" in out.data["note"] and _events(proj) == []


def test_content_that_was_there_only_for_a_moment_is_not_vouched_for(proj, tree, monkeypatch):
    from ddflow.api import pin_files as PF
    from ddflow.api import pin_vouch as PV

    _code(tree, [*LINES, "new"])
    real, reads = PV.owed, []

    def owed(*a):
        pin = tree / "snap.txt"
        good = pin.read_text()
        if not reads:  # another writer, for the first read alone
            pin.write_text("transient\n")
        reads.append(real(*a))
        pin.write_text(good)
        return reads[-1]

    monkeypatch.setattr(PV, "owed", owed)
    out = PF.pins_regenerate(proj, start=tree, only="golden-snapshots")
    assert "not on record" in out.data["note"] and _events(proj) == []


def test_a_second_read_git_cannot_answer_spends_nothing(proj, tree, monkeypatch):
    from ddflow.api import pin_files as PF
    from ddflow.api import pin_vouch as PV
    from ddflow.services import pins_cover as PC

    _code(tree, [*LINES, "bypassed"])
    _bypass(tree)
    _commit(tree, "work")
    code, out, err = _regenerate(tree, "--approval", "request")
    assert code == 3, out + err
    log, cfg = EventLog(proj, "bot"), Config.load(proj)
    ((aid, row),) = asks_of(fold(log.read_all(), strict=False)).items()
    E.answer(log, cfg, aid, "approved", actor=A.resolve_actor(cfg, "me"), digest=row["digest"])
    real, reads = PV.owed, []

    def owed(*a):
        if reads:
            raise PC.CannotTell("git timed out")
        reads.append(real(*a))
        return reads[-1]

    monkeypatch.setattr(PV, "owed", owed)
    got = PF.pins_regenerate(
        proj, start=tree, only="golden-snapshots", approval=aid, agent="bot"
    )  # fmt: skip
    assert got.exit == 3 and "git timed out" in got.reason, got
    assert _events(proj) == []
    assert asks_of(fold(EventLog(proj, "p").read_all(), strict=False))[aid]["used"] == 0


def test_two_files_never_share_a_recorded_name():
    from ddflow.services import pins_cover as PC

    names = [os.fsdecode(b) for b in (b"a\xe9.txt", b"a\\xe9.txt", b"a\\\xe9.txt", b"a.txt")]
    assert len({PC.named(n) for n in names}) == len(names)
    assert PC.named("a.txt") == "a.txt"


def test_a_pin_name_that_is_not_utf8_is_judged_like_any_other(proj, tree):
    recipes = RECIPES.replace('["snap.txt"]', '["snap.txt", "snaps"]')
    (proj / ".ddflow" / "pins.toml").write_text(recipes)
    _commit(proj, "a directory of pins")
    git(tree, "merge", "-q", "--ff-only", "main")
    (tree / "snaps").mkdir()
    (tree / "snaps" / os.fsdecode(b"caf\xe9.txt")).write_text("odd name\n")
    _commit(tree, "work")
    out = _merge(proj)
    assert out.exit == 3 and "no approval on record" in out.reason, out.reason
    _approved(proj, tree)
    out = _merge(proj)
    assert out.exit == 0, out.reason


def test_every_recipe_that_owns_a_file_must_have_checked_it(proj, tree):
    both = RECIPES + RECIPES.replace("golden-snapshots", "loop-transcript")
    for top in (proj, tree):
        (top / ".ddflow" / "pins.toml").write_text(both)
    _commit(proj, "a second owner of the file")
    _code(tree, [*LINES, "new"])
    code, out, err = _regenerate(tree, agent="")
    assert code == 0 and "not on record" in out + err, out + err
    assert _events(proj) == []
    code, out, err = run_cli(tree, "pins", "regenerate")
    assert code == 0, out + err
    assert list(_events(proj)[-1].data["vouched"]) == ["snap.txt"]


def test_an_approval_covers_only_its_own_recipe(proj, tree):
    """Two behavioural pins bypassed, one approved: the other still refuses."""
    two = RECIPES + RECIPES.replace("golden-snapshots", "loop-transcript").replace(
        "snap.txt", "loop.txt"
    ).replace("gen.py", "gen2.py")
    for top in (proj, tree):
        (top / ".ddflow" / "pins.toml").write_text(two)
        (top / "gen2.py").write_text(GEN.replace("snap.txt", "loop.txt"))
    _commit(proj, "a second pin's recipe")
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    subprocess.run([sys.executable, "gen2.py"], cwd=tree, check=True)
    _commit(tree, "work")
    _approved(proj, tree)
    out = _merge(proj)
    assert out.exit == 3 and "loop.txt" in out.reason and "snap.txt" not in out.reason, out.reason


def test_a_git_that_cannot_answer_refuses(proj, tree, monkeypatch):
    from ddflow.services import pins_cover as PC

    _code(tree, [*LINES, "new"])
    _commit(tree, "work")

    def broken(*_a, **_k):
        raise PC.CannotTell("git timed out")

    monkeypatch.setattr(PC, "unapproved", broken)
    out = _merge(proj)
    assert out.exit == 3 and "git timed out" in out.reason, out.reason
