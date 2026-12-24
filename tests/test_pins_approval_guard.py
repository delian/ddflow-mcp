"""Bb63b008bba: a BEHAVIOURAL pin could be re-recorded with no approval by running its test with
`DDFLOW_UPDATE_GOLDEN=1` (or `pytest --snapshot-update`), and `ddflow merge` landed it: the merge
leaves pin files out of review staleness, so the approval is the only check on them.

`[merge].unapproved_pins = "refuse"` (default): the merge, and the completion of a branch landed
by hand, refuse a behavioural pin whose content no `pins regenerate` recorded. What a sync
brought from the base is not the item's; the refusal names the approved command."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git

from ddflow import api
from ddflow.api import pin_evidence as PEV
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
    return [e for e in EventLog(proj, "probe").read_all() if e.kind == "pins.regenerated"]


def _merge(proj: Path):
    return api.merge_item(proj, "T1", agent="bot")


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


def _main_moves(proj: Path) -> None:
    _code(proj, ["changed on main", *LINES[1:]])
    _bypass(proj)
    _commit(proj, "main's own pin")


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


def test_a_branch_landed_by_hand_is_refused_at_complete_and_by_a_late_merge(proj, tree):
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    (proj / "elsewhere.txt").write_text("main moves\n")
    _commit(proj, "main moves")
    git(proj, "merge", "-q", "--no-ff", "--no-edit", git(tree, "rev-parse", "--abbrev-ref", "HEAD"))
    said = _blockers(proj)
    assert "snap.txt" in said, said
    assert "ddflow pins regenerate --only golden-snapshots --approval request" in said, said
    late = _merge(proj)  # recording that landing now is refused for the same reason
    assert late.exit == 3 and "snap.txt" in late.reason, late.reason
    _approved(proj, tree)  # and the approved route, in the item's tree, settles both
    assert "snap.txt" not in _blockers(proj)
    late = _merge(proj)
    assert late.exit == 0, late.reason


def _fast_forward(proj: Path, tree: Path) -> str:
    git(proj, "merge", "-q", "--ff-only", git(tree, "rev-parse", "--abbrev-ref", "HEAD"))
    return _blockers(proj)


def _blockers(proj: Path) -> str:
    """What stops the completion (never a warning): other gates of the fixture are open too."""
    out = api.complete(proj, "T1", check=True, agent="bot")
    assert out.exit == 1, out
    return " ".join(out.data["blockers"])


def test_a_branch_fast_forwarded_by_hand_is_refused_at_complete(proj, tree):
    _main_moves(proj)
    git(tree, "merge", "-q", "--ff-only", "main")  # what main wrote is not the item's
    _code(tree, ["changed on main", *LINES[1:], "new"])
    _bypass(tree)
    _commit(tree, "work")
    said = _fast_forward(proj, tree)
    assert "snap.txt" in said and "--approval request" in said, said
    _approved(proj, tree)
    assert "snap.txt" not in _fast_forward(proj, tree)


@pytest.mark.parametrize("how", ["rebase", "cherry-pick"])
def test_a_fast_forward_of_replayed_commits_is_refused_too(proj, tree, how):
    """The reflog names a rebase once, and a cherry-pick by its own word, not as `commit`."""
    for line in ("one", "two"):  # the pin changes in the first commit only
        _code(tree, [*LINES, line])
        if line == "one":
            _bypass(tree)
        _commit(tree, line)
    made = git(tree, "rev-list", "--reverse", "main..HEAD").split()
    (proj / "elsewhere.txt").write_text("main moves\n")
    _commit(proj, "main moves")
    if how == "rebase":
        git(tree, "rebase", "-q", "main")
    else:
        git(tree, "reset", "-q", "--hard", "main")
        git(tree, "cherry-pick", *made)
    assert "snap.txt" in _fast_forward(proj, tree)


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


@pytest.mark.parametrize("how", [("merge", "-q", "--ff-only"), ("reset", "-q", "--hard")])
def test_commits_another_branch_made_count_when_landed_by_hand(proj, tree, how):
    """B400d32c560: the item branch's own reflog does not name them; the base's says what it was."""
    side = proj.parent / "side"
    git(proj, "worktree", "add", "-q", "-b", "side", str(side))
    _code(side, [*LINES, "new"])
    _bypass(side)
    _commit(side, "bypassed on the side")
    git(tree, *how, "side")
    assert "snap.txt" in _fast_forward(proj, tree)


def test_a_branch_squashed_by_hand_and_deleted_is_not_passed(proj, tree):
    """No gate need have seen its last commit: nothing left here says what landed."""
    (tree / "other.txt").write_text("x\n")
    _commit(tree, "clean")
    code, out, err = run_cli(
        tree, "gate", "record", "T1", "implement", "--outcome", "passed", "--evidence", "ran it",
        agent="bot",
    )  # fmt: skip
    assert code == 0, out + err
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    branch = git(tree, "rev-parse", "--abbrev-ref", "HEAD")
    git(proj, "merge", "-q", "--squash", branch)
    git(proj, "commit", "-qm", "squashed")
    git(tree, "checkout", "-q", "--detach")
    git(proj, "branch", "-q", "-D", branch)
    assert "could not verify" in _blockers(proj)


def test_a_pin_squashed_onto_main_by_hand_is_refused_by_the_merge_too(proj, tree):
    """main holds the new content already; the branch did not take it from there."""
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    git(proj, "merge", "-q", "--squash", git(tree, "rev-parse", "HEAD"))
    git(proj, "commit", "-qm", "squashed")
    assert "snap.txt" in _blockers(proj)
    out = _merge(proj)
    assert out.exit == 3 and "snap.txt" in out.reason, out.reason


def test_a_pin_the_hand_merge_itself_wrote_is_judged(proj, tree):
    (tree / "other.txt").write_text("x\n")
    _commit(tree, "work")
    (proj / "elsewhere.txt").write_text("main moves\n")
    _commit(proj, "main moves")
    git(proj, "merge", "-q", "--no-ff", "--no-commit", git(tree, "rev-parse", "HEAD"))
    (proj / "snap.txt").write_text("written in the merge\n")
    _commit(proj, "merge it")
    assert "snap.txt" in _blockers(proj)


@pytest.mark.parametrize("how", ["sha", "twice", "through a side"])
def test_a_fast_forward_is_found_whatever_its_words(proj, tree, how):
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    git(proj, "merge", "-q", "--ff-only", git(tree, "rev-parse", "HEAD"))
    if how == "twice":
        (tree / "other.txt").write_text("x\n")
        _commit(tree, "more")
        git(proj, "merge", "-q", "--ff-only", git(tree, "rev-parse", "HEAD"))
    if how == "through a side":  # the base left the tip for a commit with the same pin, and back
        tip = git(tree, "rev-parse", "HEAD")
        side = git(proj, "commit-tree", f"{tip}^{{tree}}", "-p", f"{tip}~1", "-m", "the same pin")
        for sha in (side, tip):  # the ref alone: the working tree holds the event log
            git(proj, "update-ref", "-m", f"reset: moving to {sha}", "refs/heads/main", sha)
    assert "snap.txt" in _blockers(proj)


def test_a_hand_landing_nothing_can_date_is_not_passed(proj, tree):
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    git(proj, "merge", "-q", "--ff-only", git(tree, "rev-parse", "--abbrev-ref", "HEAD"))
    git(proj, "reflog", "expire", "--expire=now", "--all")
    assert "could not verify" in _blockers(proj)


def test_a_branch_with_nothing_of_its_own_is_not_blamed_for_mains_pins(proj, tree):
    _main_moves(proj)
    git(tree, "merge", "-q", "--ff-only", "main")
    assert "snap.txt" not in _fast_forward(proj, tree)


def test_a_request_the_forge_squashed_is_judged_at_complete(proj, tree):
    """Its branch never becomes an ancestor of main, and main holds the pin's new blob."""
    from types import SimpleNamespace

    from ddflow.api.lifecycle import merge_pins as MP

    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    branch = git(tree, "rev-parse", "--abbrev-ref", "HEAD")
    git(proj, "merge", "-q", "--squash", branch)
    git(proj, "commit", "-qm", "squashed on the forge")
    head = git(tree, "rev-parse", "HEAD")

    def judged(name: str, sha: str) -> SimpleNamespace:
        it = SimpleNamespace(
            kind="task", branch=name, merged_sha="", promote_to="", base="main",
            pr=SimpleNamespace(state="merged", head_sha=sha), gates={},
        )  # fmt: skip
        v = SimpleNamespace(blockers=[], warnings=[])
        MP.landed_unapproved(proj, Config.load(proj), EventLog(proj, "bot"), it, v, [])
        return v

    for name in (branch, "deleted-after-the-merge"):
        v = judged(name, head)
        assert len(v.blockers) == 1 and "snap.txt" in v.blockers[0]
    git(tree, "reset", "-q", "--hard", "main~1")  # the branch moved on: the merged head counts
    assert "snap.txt" in judged(branch, head).blockers[0]
    for name, sha in (("deleted-after-the-merge", "0" * 40), (branch, "0" * 40), (branch, "")):
        missing = judged(name, sha)
        assert "could not verify" in missing.blockers[0]
        assert ("git fetch" if sha else "ddflow pr sync") in missing.blockers[0]


def test_a_branch_landed_by_hand_and_deleted_is_judged_by_its_last_gated_commit(proj, tree):
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    code, out, err = run_cli(
        tree, "gate", "record", "T1", "implement", "--outcome", "passed", "--evidence", "ran it",
        agent="bot",
    )  # fmt: skip
    assert code == 0, out + err
    branch = git(tree, "rev-parse", "--abbrev-ref", "HEAD")
    (proj / "elsewhere.txt").write_text("main moves\n")
    _commit(proj, "main moves")
    git(proj, "merge", "-q", "--no-ff", "--no-edit", branch)
    git(tree, "checkout", "-q", "--detach")
    git(proj, "branch", "-q", "-D", branch)
    assert "snap.txt" in _blockers(proj)


@pytest.mark.parametrize("branch_is", ["deleted", "moved back"])
def test_a_commit_made_after_the_last_gate_is_judged_too(proj, tree, branch_is):
    (tree / "other.txt").write_text("clean\n")
    _commit(tree, "clean")
    code, out, err = run_cli(
        tree, "gate", "record", "T1", "implement", "--outcome", "passed", "--evidence", "ran it",
        agent="bot",
    )  # fmt: skip
    assert code == 0, out + err
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "after the gate")
    (proj / "elsewhere.txt").write_text("main moves\n")
    _commit(proj, "main moves")
    branch = git(tree, "rev-parse", "--abbrev-ref", "HEAD")
    git(proj, "merge", "-q", "--no-ff", "--no-edit", branch)
    if branch_is == "deleted":
        git(tree, "checkout", "-q", "--detach")
        git(proj, "branch", "-q", "-D", branch)
    else:
        git(tree, "reset", "-q", "--hard", "HEAD~1")
    assert "snap.txt" in _blockers(proj)


@pytest.mark.parametrize("how", ["restored", "approved"])
def test_a_pin_put_right_after_the_last_gate_is_not_held_against_the_landing(proj, tree, how):
    """What the merge commit landed is judged, not what the gated commit held on the way."""
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "bypassed")
    code, out, err = run_cli(
        tree, "gate", "record", "T1", "implement", "--outcome", "passed", "--evidence", "ran it",
        agent="bot",
    )  # fmt: skip
    assert code == 0, out + err
    if how == "restored":
        _code(tree, LINES)
        _bypass(tree)
        _commit(tree, "put back")
    else:
        _approved(proj, tree)
        (tree / "other.txt").write_text("x\n")
        _commit(tree, "more")
    (proj / "elsewhere.txt").write_text("main moves\n")
    _commit(proj, "main moves")
    git(proj, "merge", "-q", "--no-ff", "--no-edit", git(tree, "rev-parse", "HEAD"))
    assert "snap.txt" not in _blockers(proj)


def test_a_branch_moved_back_after_its_landing_is_not_believed(proj, tree):
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    code, out, err = run_cli(
        tree, "gate", "record", "T1", "implement", "--outcome", "passed", "--evidence", "ran it",
        agent="bot",
    )  # fmt: skip
    assert code == 0, out + err
    (proj / "elsewhere.txt").write_text("main moves\n")
    _commit(proj, "main moves")
    git(proj, "merge", "-q", "--no-ff", "--no-edit", git(tree, "rev-parse", "HEAD"))
    git(tree, "reset", "-q", "--hard", "main~1")
    assert "snap.txt" in _blockers(proj)


def test_a_commit_message_does_not_pass_for_a_sync(proj, tree, monkeypatch):
    monkeypatch.setenv("GIT_COMMITTER_DATE", "1797000000 +0000")  # one second for both reflogs
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "re-record main: golden")
    assert "snap.txt" in _fast_forward(proj, tree)


def test_a_merge_named_fast_forward_is_still_the_branchs_own(proj, tree):
    """git's reflog says how a merge was made, whatever its message says."""
    git(tree, "branch", "-q", "side")
    (tree / "other.txt").write_text("x\n")
    _commit(tree, "work")
    git(proj, "worktree", "add", "-q", str(proj.parent / "side"), "side")
    side = proj.parent / "side"
    _code(side, [*LINES, "new"])
    _bypass(side)
    _commit(side, "bypassed on the side")
    git(tree, "merge", "-q", "--no-ff", "-m", "Fast-forward", "side")
    assert "snap.txt" in _fast_forward(proj, tree)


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
