"""B005413b47c: a regenerated pin file changed after a review made the merge refuse the review as
stale, though `ddflow review` leaves pin files out of the diff, so no round could clear it. A file
the review excludes cannot make a review stale; a real change still does."""

from __future__ import annotations

import json

from conftest import pass_pipeline, run_cli
from test_stop_protocol import AGENT, _as, _claimed, _git, _item, _with_commit

PINS = (
    '[[pin]]\nname = "fixture"\nfiles = ["pin.json"]\n'
    'check = ["{python}", "-c", "pass"]\nregen = ["{python}", "-c", "pass"]\n'
)


def _reviewed(repo):
    """A pin recipe on main, an item holding a.py and pin.json, every gate recorded, and the
    reviews passed at the head that holds both files."""
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "config", "pins.derived", '["fixture"]')[0] == 0  # no approval needed
    (repo / ".ddflow" / "pins.toml").write_text(PINS)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    tree = _claimed(repo, globs="a.py,pin.json")
    (tree / "pin.json").write_text('{"v": 1}\n')
    _with_commit(tree, "a.py")
    _git(tree, "add", "pin.json")
    _git(tree, "commit", "-qm", "pin")
    pass_pipeline(repo, "T1", omit=("merge",))
    return tree


def _change_then_rerecord(repo, tree, name, text):
    (tree / name).write_text(text)
    _git(tree, "commit", "-qam", f"change {name}")
    code, out, err = run_cli(repo, "--json", "gate", "status", "T1")
    assert code == 0, out + err
    for gate in json.loads(out)["pipeline"]:
        if gate not in ("rubber_duck", "critic", "merge"):
            args = ["--outcome", "passed", "--evidence", f"{gate} again"]
            assert run_cli(repo, "gate", "record", "T1", gate, *args)[0] == 0


def _merge(repo):
    code, out, err = _as(repo, AGENT, "merge", "T1")
    return code, " ".join((out + err).split())


def test_a_regenerated_pin_file_does_not_stale_the_reviews(repo):
    tree = _reviewed(repo)
    _change_then_rerecord(repo, tree, "pin.json", '{"v": 2}\n')
    code, text = _merge(repo)
    assert code == 0 and "evidence is stale" not in text, text
    assert _item(repo).merged_sha


def test_a_real_change_still_stales_the_reviews(repo):
    tree = _reviewed(repo)
    _change_then_rerecord(repo, tree, "a.py", "x = 1\n\n\ndef new_behaviour():\n    return 2\n")
    code, text = _merge(repo)
    assert code == 3 and "evidence is stale" in text, text
    assert not _item(repo).merged_sha
