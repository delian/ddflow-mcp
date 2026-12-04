"""A skipped gate auto-files ONE follow-up task to re-run that gate later.

The follow-up's scope is only to RE-RUN the gate on the item (`ddflow gate run <id>
<gate>` and record the honest outcome) -- never to repair the gate-check code, never to
redo the item's payload. It is dropped when the item is abandoned; re-recording the gate
non-skipped also settles it, and so does completing the item unless the skipped gate is REQUIRED (then the follow-up stays as open skip debt, B909b7e2666).

Configurable per ``[gates].skip_followup`` = auto | warn | off (default auto), respecting
the company -> project -> local override order. These are the regression tests for that
behaviour: a skip only ADDS the follow-up, so a skip today records nothing extra.
"""

import pytest
from conftest import run_cli, write_config
from test_na_required_gate import _worktree_with_change

from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.phase_guard import settled_tasks


def _fold(repo):
    return fold(EventLog(repo).read_all(), strict=False)


def _followups(repo, item: str):
    """Every OWED follow-up task that re-runs a gate on ``item``, oldest first.

    Mirrors the production ``_open``: neither removed nor finished (terminal) counts."""
    st = _fold(repo)
    return [
        i
        for i in st.items.values()
        if getattr(i, "followup_of", "") == item and not i.removed and not i.terminal
    ]


def _add(repo, item: str = "T1"):
    run_cli(repo, "task", "add", item, "--title", f"{item} fixture", "--globs", "a.py")
    return _fold(repo)


def test_a_gate_skip_autofiles_one_followup(repo):
    """Skipping a gate files exactly ONE follow-up task that re-runs that gate."""
    _add(repo)
    code, out, err = run_cli(
        repo, "gate", "skip", "T1", "dedupe", "--reason", "no shared code touched"
    )
    assert code == 0, f"{out}{err}"
    fups = _followups(repo, "T1")
    assert len(fups) == 1, f"expected exactly one follow-up, got {[f.id for f in fups]}"
    assert fups[0].followup_gate == "dedupe", fups[0]
    assert "re-run" in fups[0].title.lower() or "re-run" in fups[0].body.lower()


@pytest.mark.parametrize("policy", ["auto", "warn"])
def test_a_skip_outside_the_pipeline_records_no_followup(repo, policy):
    _add(repo)
    write_config(repo, [("gates.skip_followup", policy)])

    code, out, err = run_cli(
        repo, "gate", "skip", "T1", "docs", "--reason", "no documentation change"
    )

    assert code == 0, out + err
    assert _fold(repo).items["T1"].gate_outcome("docs") == "skipped"
    assert _followups(repo, "T1") == []
    assert "skip_followup" not in out + err


def test_a_task_with_only_document_changes_uses_the_effective_pipeline_for_skip_followups(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "docs/note.md")
    _worktree_with_change(repo, "docs/note.md")

    code, out, err = run_cli(
        repo, "gate", "skip", "T1", "bug_hunt", "--reason", "documentation only", agent="a1"
    )

    assert code == 0, out + err
    assert _fold(repo).items["T1"].gate_outcome("bug_hunt") == "skipped"
    assert _followups(repo, "T1") == []

    code, out, err = run_cli(
        repo, "gate", "skip", "T1", "dedupe", "--reason", "defer duplicate check", agent="a1"
    )

    assert code == 0, out + err
    assert _fold(repo).items["T1"].gate_outcome("dedupe") == "skipped"
    assert [followup.followup_gate for followup in _followups(repo, "T1")] == ["dedupe"]


def test_a_gate_skip_autofiles_none_when_disabled(repo):
    """`skip_followup = off` files no follow-up for the same skip."""
    _add(repo)
    write_config(repo, [("gates.skip_followup", "off")])
    code, out, err = run_cli(
        repo, "gate", "skip", "T1", "dedupe", "--reason", "no shared code touched"
    )
    assert code == 0, f"{out}{err}"
    assert _followups(repo, "T1") == []


def test_abandoning_the_item_drops_the_followup(repo):
    """The follow-up is dropped when its item is abandoned."""
    _add(repo)
    run_cli(repo, "gate", "skip", "T1", "dedupe", "--reason", "no shared code touched")
    fups = _followups(repo, "T1")
    assert len(fups) == 1

    code, out, err = run_cli(repo, "abandon", "T1", "--reason", "decided against it")
    assert code == 0, f"{out}{err}"
    st = _fold(repo)
    assert all(st.items[f.id].removed for f in fups), [(f.id, st.items[f.id].removed) for f in fups]


def test_rerecording_the_gate_non_skipped_settles_the_followup(repo):
    """Recording the gate's outcome as a non-skip settles the follow-up."""
    _add(repo)
    run_cli(repo, "gate", "skip", "T1", "dedupe", "--reason", "deferred")
    fups = _followups(repo, "T1")
    assert len(fups) == 1

    code, out, err = run_cli(
        repo,
        "gate",
        "record",
        "T1",
        "dedupe",
        "--outcome",
        "passed",
        "--evidence",
        "checked duplicates",
    )
    assert code == 0, f"{out}{err}"
    st = _fold(repo)
    assert all(st.items[f.id].removed for f in fups), [(f.id, st.items[f.id].removed) for f in fups]


def test_warn_reports_but_files_nothing(repo):
    """`skip_followup = warn` mentions the follow-up in the output and files none."""
    _add(repo)
    write_config(repo, [("gates.skip_followup", "warn")])
    code, out, err = run_cli(
        repo, "gate", "skip", "T1", "dedupe", "--reason", "no shared code touched"
    )
    assert code == 0, f"{out}{err}"
    assert "skip_followup" in f"{out}{err}", (
        f"the skip output must report the un-filed follow-up: {out}{err}"
    )
    assert _followups(repo, "T1") == []


def test_a_gate_skip_followup_does_not_block_the_phase_close(repo):
    """A skipped gate's follow-up must never hold its item's phase open: it is the
    re-run reminder settled with the item, not the phase's remaining work. A phase whose
    real tasks are done closes even when a follow-up still shows open (it resolves on
    its own when the gate is re-recorded or the item settles)."""
    run_cli(repo, "phase", "add", "P1", "--title", "Phase one")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--parent", "P1", "--globs", "a.py")
    code, out, err = run_cli(
        repo, "gate", "skip", "T1", "dedupe", "--reason", "no shared code touched"
    )
    assert code == 0, f"{out}{err}"
    fups = _followups(repo, "T1")
    assert len(fups) == 1, f"fixture: the skip filed one follow-up, got {fups}"
    assert fups[0].parent == "P1", "fixture: the follow-up landed in the item's phase"

    # The real task under P1 is done; only the follow-up remains open. The close
    # condition must not count that follow-up as open work holding the phase open.
    EventLog(repo, "operator").append(
        "item.completed", "T1", {"kind": "task", "evidence": "shipped it"}
    )
    st = _fold(repo)
    assert st.items["T1"].terminal, "fixture: the real task is done"
    err, tasks, done = settled_tasks(st.items["P1"], st, "phase.close", "P1", hint="")
    assert err is None, f"the follow-up held the phase open: {err}"
    assert done == 1, (done, [t.id for t in tasks])
    assert any(getattr(t, "followup_of", "") for t in tasks), tasks


def test_a_finished_followup_is_not_an_open_rerun(repo):
    """A follow-up that reached a terminal state is not 'owed': skipping the gate again
    files a FRESH follow-up, not 'already re-runs'. Reverts to not filtering `terminal`
    would make the second skip file nothing."""
    _add(repo)
    code, out, err = run_cli(
        repo, "gate", "skip", "T1", "dedupe", "--reason", "no shared code touched"
    )
    assert code == 0, f"{out}{err}"
    first = _followups(repo, "T1")
    assert len(first) == 1

    # Abandon the follow-up ITSELF (terminal, not removed): it is done with, but so is
    # its claim to be the re-run owed for T1.
    code, out, err = run_cli(repo, "abandon", first[0].id, "--reason", "re-run happened elsewhere")
    assert code == 0, f"{out}{err}"

    code, out, err = run_cli(
        repo, "gate", "skip", "T1", "dedupe", "--reason", "still no shared code touched"
    )
    assert code == 0, f"{out}{err}"
    fups = _followups(repo, "T1")
    assert len(fups) == 1, f"expected one fresh follow-up, got {[f.id for f in fups]}"
    assert fups[0].id != first[0].id


# -- B909b7e2666: the follow-up of a REQUIRED skipped gate outlives the item's completion --


def _skipped_required_item(repo):
    """T1 completed over a SKIPPED required gate (unit_tests), by force."""
    run_cli(repo, "init")
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write("\n[agent]\nreviewer_family_must_differ = false\n")
    run_cli(repo, "workflow", "pipeline", "task", "implement,unit_tests,merge")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    run_cli(repo, "claim", "T1", "--no-worktree")
    run_cli(repo, "gate", "record", "T1", "implement", "--outcome", "passed")
    run_cli(repo, "gate", "record", "T1", "merge", "--outcome", "passed")
    code, out, err = run_cli(repo, "gate", "skip", "T1", "unit_tests", "--reason", "baseline red")
    assert code == 0, f"{out}{err}"
    assert len(_followups(repo, "T1")) == 1, "fixture: the skip filed its follow-up"
    code, out, err = run_cli(repo, "complete", "T1", "--force")
    assert code == 0, f"{out}{err}"
    assert _fold(repo).items["T1"].terminal, "fixture: T1 completed"


def test_the_followup_of_a_required_skip_survives_the_completion(repo):
    """The completion used to remove the re-run reminder ('settled: its item settled'),
    so a force-completed item owed a gate nobody was told about."""
    _skipped_required_item(repo)
    fups = _followups(repo, "T1")
    assert len(fups) == 1, f"the completion dropped the re-run follow-up: {fups}"
    assert fups[0].followup_gate == "unit_tests"


def test_rerecording_the_required_gate_after_completion_settles_the_followup(repo):
    _skipped_required_item(repo)
    fups = _followups(repo, "T1")
    assert len(fups) == 1
    code, out, err = run_cli(
        repo, "gate", "record", "T1", "unit_tests", "--outcome", "passed", "--evidence", "ran"
    )
    st = _fold(repo)
    assert all(st.items[f.id].removed for f in fups), f"{code}: {out}{err}"


def test_waiving_the_followup_ends_the_debt(repo):
    """A person (or agent with the reason) waives the debt by abandoning the follow-up."""
    _skipped_required_item(repo)
    (fup,) = _followups(repo, "T1")
    code, out, err = run_cli(repo, "abandon", fup.id, "--reason", "waived: re-run is moot")
    assert code == 0, f"{out}{err}"
    assert _followups(repo, "T1") == []


def test_verify_names_the_owed_rerun_of_a_forced_completion(repo):
    _skipped_required_item(repo)
    (fup,) = _followups(repo, "T1")
    code, out, err = run_cli(repo, "verify", "T1")
    assert code != 0
    assert fup.id in f"{out}{err}", f"verify did not name the owed follow-up: {out}{err}"


def test_a_non_required_skip_still_settles_with_the_completion(repo):
    """A skipped gate that is NOT required settled the item by being skipped: its
    follow-up is not owed after completion."""
    run_cli(repo, "init")
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write("\n[agent]\nreviewer_family_must_differ = false\n")
    run_cli(repo, "workflow", "pipeline", "task", "implement,dedupe,merge")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    run_cli(repo, "claim", "T1", "--no-worktree")
    run_cli(repo, "gate", "record", "T1", "implement", "--outcome", "passed")
    run_cli(repo, "gate", "record", "T1", "merge", "--outcome", "passed")
    run_cli(repo, "gate", "skip", "T1", "dedupe", "--reason", "no shared code")
    assert len(_followups(repo, "T1")) == 1
    code, out, err = run_cli(repo, "complete", "T1")
    assert code == 0, f"{out}{err}"
    assert _followups(repo, "T1") == []
