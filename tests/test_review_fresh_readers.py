"""Bbf899e9183: `ddflow merge` left pin files (and synced shared files) out of "did the reviewed
files move", while `gate status`, `sync`, `complete` and the report passed only
`[review].doc_globs` and called the same review stale. One rule now decides which differences
count, for all of them."""

from __future__ import annotations

import json
import subprocess

import pytest
from conftest import pass_pipeline, run_cli
from helpers import checks_have_commands, run_checks
from test_merge_refuses_stale_reviews import _config, _merge
from test_review_fresh_pin_files import _change_then_rerecord, _reviewed
from test_stop_protocol import AGENT, _as, _git, _item
from test_stop_protocol_stop import _ready_to_land

REVIEWS = ("rubber_duck", "critic")
NOTE = "passed on a different tree"


def _status_stale(repo) -> dict:
    code, out, err = run_cli(repo, "--json", "gate", "status", "T1")
    assert code == 0, out + err
    return {g: why for g, why in json.loads(out).get("stale", {}).items() if g in REVIEWS}


def _report_stale(repo) -> dict:
    code, out, err = run_cli(repo, "--json", "report", "T1")
    assert code == 0, out + err
    rows = json.loads(out)["gates"]
    return {
        r["gate"]: r["earlier_tree"] for r in rows if r["gate"] in REVIEWS and r["earlier_tree"]
    }


def _complete_notes(repo) -> list[str]:
    code, out, err = _as(repo, AGENT, "complete", "T1", "--model", "claude-opus-5")
    text = out + err
    assert code == 0, text
    return [ln for ln in text.splitlines() if NOTE in ln and ln.split()[0] != "ci"]


def _review_notes(repo) -> list[str]:
    return [ln for ln in _complete_notes(repo) if any(f"{g} {NOTE}" in ln for g in REVIEWS)]


def _sync(repo) -> dict:
    (repo / "elsewhere.py").write_text("y = 1\n")
    _git(repo, "add", "elsewhere.py")
    _git(repo, "commit", "-qm", "main moves")
    code, out, err = _as(repo, AGENT, "--json", "sync", "T1")
    assert code == 0, out + err
    return json.loads(out)


def test_status_sync_and_report_agree_with_merge_on_a_regenerated_pin_file(repo):
    tree = _reviewed(repo)
    _change_then_rerecord(repo, tree, "pin.json", '{"v": 2}\n')
    assert _status_stale(repo) == {}
    data = _sync(repo)
    assert set(REVIEWS) <= set(data["gates_valid"]), data
    pass_pipeline(repo, "T1", omit=("merge", *REVIEWS))
    run_checks(repo, AGENT)
    code, text = _merge(repo)
    assert code == 0, text
    assert _report_stale(repo) == {}
    assert _review_notes(repo) == []


def test_a_real_change_is_still_stale_to_all_of_them(repo):
    tree = _reviewed(repo)
    _change_then_rerecord(repo, tree, "a.py", "x = 2\n")
    assert set(_status_stale(repo)) == set(REVIEWS)
    data = _sync(repo)
    assert set(REVIEWS) <= set(data["gates_stale"]), data


def _shared(repo):
    """An item holding a.py and a line of a `[lease].shared_globs` file, reviewed."""
    (repo / "pins.txt").write_text("one\n\n\n\n\n\nlast\n")
    _git(repo, "add", "pins.txt")
    _git(repo, "commit", "-qm", "a shared pin file")
    _config(repo, "lease.shared_globs", '["pins.txt"]', "lease.reconcile_tests", "off")
    checks_have_commands(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "config")
    tree = _ready_to_land(repo, name="a.py")
    (tree / "pins.txt").write_text("one\n\n\n\n\n\nlast\nmine\n")
    _git(tree, "commit", "-qam", "the item's own line in the pin file")
    pass_pipeline(repo, "T1", omit=("merge",))
    return tree


def _main_edits_shared(repo, tree) -> None:
    (repo / "pins.txt").write_text("zero\none\n\n\n\n\n\nlast\n")
    _git(repo, "commit", "-qam", "main changes the pin file")
    _git(tree, "merge", "-q", "--no-edit", _git(repo, "rev-parse", "HEAD"))
    pass_pipeline(repo, "T1", omit=("merge", *REVIEWS))


def test_a_shared_file_only_main_changed_is_stale_to_none_of_them(repo):
    tree = _shared(repo)
    _main_edits_shared(repo, tree)
    assert _status_stale(repo) == {}
    data = _sync(repo)
    assert set(REVIEWS) <= set(data["gates_valid"]), data
    pass_pipeline(repo, "T1", omit=("merge", *REVIEWS))
    run_checks(repo, AGENT)
    code, text = _merge(repo)
    assert code == 0, text
    assert _report_stale(repo) == {}
    assert _review_notes(repo) == []


def test_the_items_own_shared_edit_is_still_named_after_it_landed(repo):
    """After the landing the base holds the item's commits: they must still count as its own."""
    tree = _shared(repo)
    (tree / "pins.txt").write_text("one\n\n\n\n\n\nlast\nmine\nand more\n")
    _git(tree, "commit", "-qam", "the item edits the pin file after the review")
    assert set(_status_stale(repo)) == set(REVIEWS)
    _config(repo, "merge.stale_gate_evidence", "off")
    pass_pipeline(repo, "T1", omit=("merge", *REVIEWS))
    run_checks(repo, AGENT)
    code, text = _merge(repo)
    assert code == 0, text
    assert _item(repo).merged_sha
    assert set(_report_stale(repo)) == set(REVIEWS)
    assert len(_review_notes(repo)) == len(REVIEWS)


def test_an_uncommitted_shared_edit_is_not_taken_for_a_sync(repo):
    """Only commits are asked who changed a shared file: one edited in the tree and not
    committed is nobody's sync."""
    from ddflow.config import Config
    from ddflow.services.completion import review_fresh as RF

    tree = _shared(repo)
    (tree / "pins.txt").write_text("edited, not committed\n")
    it = _item(repo)
    args = (tree, Config.load(repo), it.gates["critic"].evidence, "", it.base)
    assert "pins.txt" not in RF.exempt_globs(*args)
    _git(tree, "checkout", "--", "pins.txt")
    assert "pins.txt" in RF.exempt_globs(*args)


def test_a_shared_edit_committed_in_the_kept_tree_after_landing_still_counts(repo):
    """The head compared is the kept tree's, not the landed one: later work is not exempt."""
    tree = _shared(repo)
    run_checks(repo, AGENT)
    code, text = _merge(repo, "--keep")
    assert code == 0, text
    (tree / "pins.txt").write_text("one\n\n\n\n\n\nlast\nmine\nafter the landing\n")
    _git(tree, "commit", "-qam", "an edit after the landing")
    assert set(_status_stale(repo)) == set(REVIEWS)


def _landed_notes(repo, head: str, before: str) -> list[str]:
    """The gates whose note names pins.txt when the repo's HEAD is what landed ``head``."""
    from dataclasses import replace

    from ddflow.config import Config
    from ddflow.services.completion import review_fresh as RF
    from ddflow.services.gates.stale_why import StaleNote

    landed = _git(repo, "rev-parse", "HEAD")
    it = replace(_item(repo), merged_sha=landed, merged_head=head, landed_before=before)
    notes = RF.refine_item_notes(
        repo, Config.load(repo), it, repo, landed, ["a.py", "pins.txt"], [StaleNote("critic", "")]
    )
    return [n.gate for n in notes if n.gate == "critic" and "pins.txt" in n.why]


@pytest.mark.parametrize("how", ["--no-ff", "--squash"])
def test_what_the_landing_commit_itself_wrote_is_not_a_sync(repo, how):
    """The report compares the landing commit: a resolution written there nobody reviewed."""
    tree = _shared(repo)
    head = _git(tree, "rev-parse", "HEAD")
    (repo / "pins.txt").write_text("one\n\n\n\n\n\nlast\ntheirs\n")
    _git(repo, "commit", "-qam", "main edits the same line")
    before = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(subprocess.CalledProcessError):
        _git(repo, "merge", "-q", how, "--no-edit", head)
    (repo / "pins.txt").write_text("one\n\n\n\n\n\nlast\nresolved by hand\n")
    _git(repo, "add", "-A", "pins.txt", "a.py")
    _git(repo, "commit", "-qm", "land, conflict resolved")
    assert _landed_notes(repo, head, before) == ["critic"]


@pytest.mark.parametrize("how", ["--no-ff", "--squash"])
def test_a_clean_landing_keeps_mains_shared_change_a_sync(repo, how):
    tree = _shared(repo)
    _main_edits_shared(repo, tree)
    head = _git(tree, "rev-parse", "HEAD")
    before = _git(repo, "rev-parse", "HEAD")
    _git(repo, "merge", "-q", how, "--no-edit", head)
    if how == "--squash":
        _git(repo, "commit", "-qm", "land")
    assert _landed_notes(repo, head, before) == []
