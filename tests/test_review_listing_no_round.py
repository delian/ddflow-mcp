"""A read/listing of a review's findings prints findings first and records no new round
(bug Bdd43b55a2a).

Reading the recorded round must never touch the review runner: the read attempts that
found this bug spent live review rounds against the budget. `ddflow review triage <id>`
with NO triage flag is the listing -- the same read its MCP twin performs -- so it prints
the recorded round's numbered findings FIRST, records nothing, and only a triage flag
turns it into a triage. The API's missing-verdict refusal leads with the findings too,
so the list is never hidden behind an error line.
"""

from __future__ import annotations

import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from test_review_triage import _full_review, _setup, _state

import ddflow.api.review as api
from ddflow.api.review import _rounds_used
from ddflow.core import outcome as O
from ddflow.infra.log import EventLog
from ddflow.services import review as reviewers

OK, FAIL, NOTHING, REFUSED = 0, 1, 2, 3


def _kinds(repo: Path) -> list[str]:
    return [e.kind for e in EventLog(repo).read_all()]


def test_misplaced_triage_verb_records_no_gate(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "fixture", "--globs", "a.py")
    before = _kinds(repo)

    for verb in ("triage", "show"):
        code, _out, err = run_cli(repo, "review", "T1", verb)

        assert (code, _kinds(repo)) == (FAIL, before), err
        assert f"ddflow review {verb} T1" in err


def test_gate_names_matching_verbs_keep_positional_routing(repo, monkeypatch):
    from ddflow.surfaces.commands import review as commands
    from ddflow.surfaces.startup import main

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "fixture", "--globs", "a.py")
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(
        cfg.read_text()
        + '\n[gate.show]\nprompt = "fixture"\n'
        + '\n[[reviewer]]\nname = "fixture"\nkind = "command"\ncommand = "true"\n'
        + 'model = "fixture-model"\ngates = ["triage"]\n'
    )
    requests = []

    def inert_review(repo, *, item, gate, **kwargs):
        requests.append((item, gate))
        return O.ok("review")

    monkeypatch.chdir(repo)
    monkeypatch.setattr(commands.A, "review", inert_review)
    for gate in ("triage", "show"):
        assert main(["review", "T1", gate]) == OK
    assert requests == [("T1", "triage"), ("T1", "show")]


def test_unknown_detached_review_gate_refuses_before_launch(repo, monkeypatch, capsys):
    from ddflow.surfaces.commands import review as commands
    from ddflow.surfaces.startup import main

    def unexpected_launch(*args, **kwargs):
        raise AssertionError("an unknown gate reached the job launcher")

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "fixture", "--globs", "a.py")
    before = _kinds(repo)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(commands.AJ, "job_detach", unexpected_launch)

    for args in (["unknown_fixture_gate"], ["--gate", "unknown_fixture_gate"]):
        code = main(["review", "T1", *args, "--detach"])

        assert (code, _kinds(repo)) == (REFUSED, before)
        assert "unknown review gate 'unknown_fixture_gate'" in capsys.readouterr().err


def test_unknown_review_gate_refuses_the_whole_request_before_selection(repo, monkeypatch):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "fixture", "--globs", "a.py")
    before = _kinds(repo)
    selected = []

    def select(self, pool, gate, definition):
        selected.append(gate)
        return reviewers.Selected([])

    monkeypatch.setattr(reviewers.ReviewerDispatch, "select", select)
    for gate in ("unknown_fixture_gate", "critic,unknown_fixture_gate"):
        out = api.review(repo, item="T1", gate=gate)
        assert (out.exit, selected, _kinds(repo)) == (REFUSED, [], before), out.reason
        assert "unknown review gate 'unknown_fixture_gate'" in out.reason

    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text() + '\n[gate.triage]\nprompt = "fixture"\n')
    out = api.review(repo, item="T1", gate="triage")
    assert (out.exit, selected) == (NOTHING, ["triage"]), out.reason
    assert "No reviewer is configured" in out.reason


def test_interrupted_review_with_an_unknown_gate_records_no_gate(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "fixture", "--globs", "a.py")
    before = _kinds(repo)

    out = api._terminated(
        {
            "repo": repo,
            "item": "T1",
            "gate": "critic,unknown_fixture_gate",
            "agent": "",
            "called_from": None,
        },
        "SIGTERM",
        "2000-01-01T00:00:00Z",
    )

    assert (out.exit, _kinds(repo)) == (REFUSED, before), out.reason
    assert "unknown review gate 'unknown_fixture_gate'" in out.reason


def _two_gate_setup(repo: Path, tmp_path: Path) -> None:
    """A second command reviewer serving rubber_duck, so an item has findings on two gates."""
    cli = tmp_path / "duck"
    cli.write_text(
        "#!/bin/sh\nin=$(cat)\n"
        'case "$in" in *FINDA*) printf "FINDING HIGH a.py:1\\nduck problem\\n\\n";; esac\n'
        'echo "STATUS: FINDINGS 1"\n'
    )
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(
        cfg.read_text()
        + f'\n[[reviewer]]\nname = "duck"\nkind = "command"\ncommand = "{cli}"\n'
        + 'model = "gemini-2.5-pro"\ngates = ["rubber_duck"]\nhedge = 1\n'
    )


def test_a_two_gate_listing_names_no_single_gate_in_the_recipe(repo, tmp_path):
    _setup(repo, tmp_path)
    _two_gate_setup(repo, tmp_path)
    _full_review(repo)  # critic findings
    api.review(repo, gate="rubber_duck", item="T1", full=True)
    code, out, err = run_cli(repo, "review", "triage", "T1")
    assert code == OK, (out, err)
    assert "T1.critic:" in out and "T1.rubber_duck:" in out, (out, err)
    assert "#1 [" in out and "#2 [" in out, (out, err)
    assert "record a verdict" in out
    # per-finding numbers are per gate: the recipe must not point every reading at one gate
    assert "--gate <its gate>" in out, out
    assert "#1 [" in out and out.index("#1 [") < out.index("record a verdict"), out


def test_a_listing_records_no_new_round_and_prints_findings_first(repo, tmp_path):
    _setup(repo, tmp_path)
    # Count every reviewer invocation: a listing must not add one (the read attempts that
    # gave this bug its name did -- live review rounds against the budget).
    marker = tmp_path / "reviewer-runs"
    fake = tmp_path / "fake-reviewer"
    parts = fake.read_text().splitlines(keepends=True)
    parts.insert(1, f"echo run >> '{marker}'\n")  # below the shebang
    fake.write_text("".join(parts))
    _full_review(repo)
    before = _rounds_used(_state(repo), "critic")
    runs_before = (marker.exists() and marker.read_text().strip().splitlines()) or []
    code, out, err = run_cli(repo, "review", "triage", "T1", "--gate", "critic")
    assert code == OK, (out, err)
    assert "#1 [" in out and "#2 [" in out, (out, err)
    # findings first: the numbered findings lead, the triage recipe follows
    assert out.index("#1 [") < out.index("record a verdict"), out
    # a pure read: the round stands as it was, no reviewer ran again, no triage recorded
    assert _rounds_used(_state(repo), "critic") == before
    assert marker.exists() and marker.read_text().strip().splitlines() == runs_before
    assert _kinds(repo).count("review.triaged") == 0


def test_a_triage_missing_the_verdict_still_prints_the_findings_first(repo, tmp_path):
    _setup(repo, tmp_path)
    _full_review(repo)
    before = _rounds_used(_state(repo), "critic")
    out = api.triage(repo, "T1", gate="critic", finding=1, verdict="")
    assert out.exit == FAIL
    assert "--refuted (the probe" in out.reason
    # the numbered findings come BEFORE the remedy, so the read is served first
    assert out.reason.index("#1 [") < out.reason.index("say which"), out.reason
    # the refusal records nothing: no round, no triage event
    assert _rounds_used(_state(repo), "critic") == before
    assert _kinds(repo).count("review.triaged") == 0
