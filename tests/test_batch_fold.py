"""`ddflow batch` and `ddflow task fold`: many edits, one all-or-nothing transaction."""

from __future__ import annotations

import json

from conftest import run_cli
from helpers import items_of as _items


def _setup(repo):
    run_cli(repo, "init")
    for t in ("A", "B", "C"):
        assert (
            run_cli(
                repo,
                "task",
                "add",
                t,
                "--title",
                "task item",
                "--globs",
                f"{t}.py",
                "--body",
                f"body {t}",
            )[0]
            == 0
        )
    assert (
        run_cli(
            repo, "task", "add", "D", "--title", "D fixture", "--globs", "d.py", "--needs", "B"
        )[0]
        == 0
    )


def _batch(repo, edits, *more):
    return run_cli(repo, "batch", "--edits", json.dumps(edits), *more)


def test_batch_applies_every_edit(repo):
    _setup(repo)
    code, _o, err = _batch(
        repo, [{"id": "A", "priority": 5, "add_tags": ["x"]}, {"id": "C", "append_body": "n"}]
    )
    assert code == 0, err
    items = _items(repo)
    assert items["A"].priority == 5 and items["A"].tags == ["x"]
    assert items["C"].body == "body C\n\nn"


def test_batch_dry_run_records_nothing(repo):
    _setup(repo)
    code, out, _e = _batch(repo, [{"id": "A", "priority": 5}], "--dry-run")
    assert code == 0 and "dry run" in out
    assert _items(repo)["A"].priority != 5


def test_batch_is_all_or_nothing(repo):
    _setup(repo)
    code, _o, err = _batch(repo, [{"id": "A", "priority": 5}, {"id": "ZZ", "priority": 1}])
    assert code != 0 and "ZZ" in err
    assert _items(repo)["A"].priority != 5


def test_batch_refuses_a_cycle_and_records_nothing(repo):
    _setup(repo)
    code, o, e = _batch(repo, [{"id": "B", "needs": ["D"]}, {"id": "A", "priority": 5}])
    assert code == 3 and "cycle" in o + e
    assert _items(repo)["A"].priority != 5


def test_batch_refuses_an_unknown_field_and_a_duplicate_id(repo):
    _setup(repo)
    assert _batch(repo, [{"id": "A", "bogus": 1}])[0] != 0
    assert _batch(repo, [{"id": "A", "priority": 1}, {"id": "A", "priority": 2}])[0] != 0


def test_fold_moves_body_globs_and_dependents_and_abandons(repo):
    _setup(repo)
    code, out, err = run_cli(repo, "task", "fold", "B", "A", "--reason", "dup")
    assert code == 0, err
    items = _items(repo)
    assert items["B"].state == "abandoned"
    assert items["A"].globs == ["A.py", "B.py"]
    assert "body B" in items["A"].body and items["A"].body.startswith("body A")
    assert items["D"].needs == ["A"]
    assert "D" in out


def test_fold_dry_run_changes_nothing(repo):
    _setup(repo)
    code, out, _e = run_cli(repo, "task", "fold", "B", "A", "--dry-run")
    assert code == 0 and "dry run" in out
    assert _items(repo)["B"].state != "abandoned" and _items(repo)["D"].needs == ["B"]


def test_fold_refuses_itself_and_a_claimed_duplicate(repo):
    _setup(repo)
    assert run_cli(repo, "task", "fold", "A", "A")[0] != 0
    assert run_cli(repo, "claim", "B", "--agent", "w")[0] == 0
    code, _o, err = run_cli(repo, "task", "fold", "B", "A")
    assert code == 3 and "claimed" in err


def test_apply_refuses_an_unknown_abandon_id_and_records_nothing(repo):
    from ddflow.api import batch

    _setup(repo)
    out = batch.apply(repo, [{"id": "A", "priority": 5}], abandon={"NOPE": "x"})
    assert out.exit != 0 and "NOPE" in out.reason
    assert _items(repo)["A"].priority != 5


def test_fold_json_names_the_unchanged_list(repo):
    import json as J

    _setup(repo)
    code, out, _e = run_cli(repo, "--json", "task", "fold", "B", "A", "--dry-run")
    assert code == 0 and "unchanged" in J.loads(out)


def test_batch_refuses_two_lease_retargets_and_abandoning_a_claimed_item(repo):
    from ddflow.api import batch

    _setup(repo)
    assert run_cli(repo, "claim", "A", "--agent", "w")[0] == 0
    assert run_cli(repo, "claim", "C", "--agent", "w2")[0] == 0
    code, o, e = _batch(
        repo, [{"id": "A", "add_globs": ["x1.py"]}, {"id": "C", "add_globs": ["x2.py"]}]
    )
    assert code == 3 and "more than one lease" in o + e
    out = batch.apply(repo, [], abandon={"A": "x"})
    assert out.exit == 3 and "claimed" in out.reason


def test_batch_edits_globs_of_several_unclaimed_items(repo):
    _setup(repo)
    code, _o, err = _batch(
        repo, [{"id": "A", "add_globs": ["x1.py"]}, {"id": "C", "add_globs": ["x2.py"]}]
    )
    assert code == 0, err
    assert _items(repo)["C"].globs == ["C.py", "x2.py"]


def test_an_empty_batch_is_nothing_to_do(repo):
    _setup(repo)
    assert _batch(repo, [])[0] == 2


def test_dry_run_reports_the_lease_refusal_the_real_run_gives(repo):
    _setup(repo)
    assert run_cli(repo, "claim", "A", "--agent", "w")[0] == 0
    assert run_cli(repo, "claim", "C", "--agent", "w2")[0] == 0
    edits = [{"id": "A", "add_globs": ["C.py"]}]
    dry = _batch(repo, edits, "--dry-run")
    real = _batch(repo, edits)
    assert dry[0] == real[0] == 3


def test_a_claimed_then_an_unclaimed_globs_edit_is_one_lease_retarget(repo):
    _setup(repo)
    assert run_cli(repo, "claim", "A", "--agent", "w")[0] == 0
    code, _o, err = _batch(
        repo, [{"id": "A", "add_globs": ["x1.py"]}, {"id": "C", "add_globs": ["x2.py"]}]
    )
    assert code == 0, err
    items = _items(repo)
    assert "x1.py" in items["A"].globs and "x2.py" in items["C"].globs


def test_batch_reads_edits_from_a_file_and_refuses_a_missing_one(repo, tmp_path):
    _setup(repo)
    f = tmp_path / "edits.json"
    f.write_text(json.dumps([{"id": "A", "priority": 7}]))
    assert run_cli(repo, "batch", "--file", str(f))[0] == 0
    assert _items(repo)["A"].priority == 7
    code, _o, _e = run_cli(repo, "batch", "--file", str(tmp_path / "nope.json"))
    assert code == 1


def test_a_cycle_closing_through_an_abandoned_item_is_refused(repo):
    from ddflow.api import batch

    _setup(repo)
    assert run_cli(repo, "update", "C", "--add-needs", "A")[0] == 0
    out = batch.apply(repo, [{"id": "A", "needs": ["C"]}], abandon={"C": "gone"}, agent="w")
    assert out.exit == 3 and out.data.get("cycles")


def test_an_acyclic_edge_in_an_already_cyclic_graph_is_accepted(repo):
    from ddflow.api import batch

    _setup(repo)
    # A and B already need each other: the graph is ALREADY cyclic before the batch.
    assert run_cli(repo, "update", "A", "--needs", "B")[0] == 0
    assert run_cli(repo, "update", "B", "--needs", "A")[0] == 0
    # C -> D closes no cycle, so the batch creates none: it is accepted, not refused for
    # re-reporting the pre-existing A<->B cycle under a changed tuple (roborev).
    out = batch.apply(repo, [{"id": "C", "needs": ["D"]}], agent="w")
    assert out.exit == 0, out.reason
    assert _items(repo)["C"].needs == ["D"]


def test_batch_abandon_records_stranded_dependents_and_drop_edges(repo):
    from ddflow.api import batch

    _setup(repo)
    # D needs B; abandoning B without re-pointing leaves D waiting on a dropped id, and the
    # result names it and the command that drops the edge (roborev).
    out = batch.apply(repo, [], abandon={"B": "gone"}, agent="w")
    assert out.exit == 0, out.reason
    assert out.data.get("stranded") == ["D"]
    assert out.data.get("drop_edges") and "ddflow update D" in out.data["drop_edges"][0]
    assert _items(repo)["B"].state == "abandoned"


def test_batch_abandon_dedups_a_dependent_stranded_on_two_abandoned_ids(repo):
    from ddflow.api import batch

    _setup(repo)
    assert run_cli(repo, "update", "A", "--add-needs", "B")[0] == 0
    assert run_cli(repo, "update", "A", "--add-needs", "C")[0] == 0
    # A needs B and C and D needs B, both abandoned: A is ONE stranded dependent (named
    # once though it needs two abandoned ids), and D is the other (roborev).
    out = batch.apply(repo, [], abandon={"B": "gone", "C": "gone"}, agent="w")
    assert out.exit == 0, out.reason
    assert out.data.get("stranded") == ["A", "D"]
    # A's one command drops BOTH edges to the abandoned B and C, not just the first.
    assert out.data["drop_edges"][0] == 'ddflow update A --needs ""'
    assert _items(repo)["A"].needs == ["B", "C"]
