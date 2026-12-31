"""D-merge-refuses-unrun-checks (B-merge-lands-over-failed-gate): `ddflow merge` landed an item
whose unit_tests had failed, or whose ci could not run, and its warning did not name ci."""

from __future__ import annotations

import json
import re
import sys
import tomllib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _cli_helpers
from _templates import installed_project
from conftest import run_cli
from helpers import git as _git
from helpers import requires_no_check

from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import merge_force

#: the real one, taken before tests/conftest.py replaces it for each test
UNSETTLED_CHECKS = merge_force.unsettled_checks
PIPELINE = '["implement", "ci", "unit_tests", "merge"]'


@pytest.fixture(autouse=True)
def _the_shipped_default(monkeypatch):
    monkeypatch.setattr(merge_force, "unsettled_checks", UNSETTLED_CHECKS)
    monkeypatch.setattr(_cli_helpers, "LANDS_UNCHECKED", False)


def _setup(repo: Path, *, merge: str = "", gates: str = "", file: str = "x.py") -> None:
    """T1, claimed by `bot`, with one commit on its branch."""
    installed_project(repo)
    (repo / ".ddflow" / "config.toml").write_text(
        f"[gates]\ntask_pipeline = {PIPELINE}\n{gates}\n[merge]\n{merge}\n"
    )
    # ci has a command by default; unit_tests gets one, so that both can be run here
    (repo / ".ddflow" / "gates.toml").write_text("[gate.unit_tests]\ncommand = 'true'\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", file)
    code, out, err = run_cli(repo, "--json", "claim", "T1", agent="bot")
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    (tree / file).write_text("x = 1\n")
    _git(tree, "add", file)
    _git(tree, "commit", "-qm", "work")


def _record(repo: Path, **outcomes: str) -> None:
    """What `ddflow gate run` records: an agent may not type a pass."""
    log = EventLog(repo, "ddflow-gate-run")
    for gate, outcome in outcomes.items():
        # what a run's record holds; a partial is one that awaits the scheduled whole-suite run
        evidence = {"ran_in": {"head": ""}, "ci_scope": {"scope": "selected", "deferred": True}}
        if gate == "unit_tests":
            evidence = {"ran_in": {"head": ""}, "scope": "deferred"}
        log.append(
            f"gate.{outcome}",
            "T1",
            {"gate": gate, "by": "ddflow", "reason": "said so", "evidence": evidence},
        )


def _merge(repo: Path, *more: str) -> tuple[int, str]:
    code, out, err = run_cli(repo, "merge", "T1", *more, agent="bot")
    return code, out + err


def _landed(repo: Path) -> bool:
    return any(e.kind == "worktree.merged" for e in EventLog(repo).read_all())


@pytest.mark.parametrize(
    ("ci", "unit_tests", "named"),
    [
        ("passed", "failed", "unit_tests failed"),
        ("unavailable", "passed", "ci unavailable"),
        ("", "passed", "ci not run"),
        ("passed", "unavailable", "unit_tests unavailable"),
        ("passed", "", "unit_tests not run"),
    ],
)
def test_a_check_without_a_good_result_refuses_the_merge(repo, ci, unit_tests, named):
    _setup(repo)
    _record(repo, **{g: o for g, o in (("ci", ci), ("unit_tests", unit_tests)) if o})
    code, said = _merge(repo)
    gate = named.split()[0]
    assert code == 3 and named in said, said
    assert f"ddflow gate run T1 {gate}" in said and "--force" in said, said
    assert "--outcome" not in said, "no advice to record a result by hand"
    assert not _landed(repo)


@pytest.mark.parametrize("outcome", ["passed", "partial"])
def test_a_check_that_ran_lands(repo, outcome):
    _setup(repo)
    _record(repo, ci=outcome, unit_tests="passed")
    code, said = _merge(repo)
    assert code == 0 and _landed(repo), said
    assert "ci=" not in said, "the scheduled run settles a deferred one"


def test_a_project_can_require_no_check(repo):
    _setup(repo, merge="checks = []")
    _record(repo, unit_tests="failed")
    code, said = _merge(repo)
    assert code == 0 and _landed(repo), said


def test_the_helper_for_other_tests_replaces_what_the_project_says(repo):
    _setup(repo, merge='checks = ["ci"]\nrequire_gates = "warn"')
    requires_no_check(repo)
    requires_no_check(repo)
    assert Config.load(repo).merge.checks == []


def test_the_helper_leaves_another_sections_setting_alone(tmp_path):
    path = tmp_path / ".ddflow" / "config.toml"
    path.parent.mkdir()
    for before in ("", "[merge]\n", '[merge]\nchecks = ["ci"]\nstale_pins = "warn"\n'):
        path.write_text(f'[ci]\nchecks = ["a"]\n\n{before}\n[other]\nchecks = ["b"]\n')
        requires_no_check(tmp_path)
        got = tomllib.loads(path.read_text())
        assert got["merge"].pop("checks") == [] and got["ci"] == {"checks": ["a"]}
        assert got["other"] == {"checks": ["b"]}
        assert got["merge"] == ({"stale_pins": "warn"} if "stale" in before else {})


def test_a_check_left_out_of_the_list_is_not_required(repo):
    _setup(repo, merge='checks = ["unit_tests"]')
    _record(repo, unit_tests="passed")
    code, said = _merge(repo)
    assert code == 0 and _landed(repo), said


@pytest.mark.parametrize("recorded", [{}, {"unit_tests": "failed"}])
def test_a_documents_only_item_owes_no_check(repo, recorded):
    _setup(repo, file="notes.md")
    _record(repo, **recorded)
    code, said = _merge(repo)
    assert code == 0 and _landed(repo), said


def test_an_operators_approval_lands_it_and_the_record_names_the_check(repo):
    _setup(repo)
    _record(repo, ci="unavailable", unit_tests="passed")
    code, said = _merge(repo, "--force", "--approval", "request")
    assert code == 3, said
    ask = re.search(r"(Q[0-9a-f]+)", said).group(1)
    asked = asks_of(fold(EventLog(repo).read_all(), strict=False))[ask]
    code, out, err = run_cli(repo, "approvals", "approve", ask, "--digest", asked["digest"][:12])
    assert code == 0, out + err
    code, said = _merge(repo, "--force", "--approval", ask)
    assert code == 0 and _landed(repo), said
    (forced,) = [e for e in EventLog(repo).read_all() if e.kind == "merge.forced"]
    assert "ci=unavailable" in json.dumps(forced.data["unmet_gates"])


def _approved(repo: Path) -> str:
    """A request to force this merge, approved by a person."""
    _code, said = _merge(repo, "--force", "--approval", "request")
    ask = re.search(r"(Q[0-9a-f]+)", said).group(1)
    asked = asks_of(fold(EventLog(repo).read_all(), strict=False))[ask]
    code, out, err = run_cli(repo, "approvals", "approve", ask, "--digest", asked["digest"][:12])
    assert code == 0, out + err
    return ask


def test_every_owed_check_is_named_whatever_holds_them():
    from ddflow.core.model import Item
    from ddflow.services.gates import checks_without_result

    said = checks_without_result(Item(id="T1", kind="task"), Config(), iter(["unit_tests", "ci"]))
    assert said == {"ci": "not run", "unit_tests": "not run"}


def test_an_approval_of_one_state_does_not_cover_another(repo):
    _setup(repo)
    _record(repo, ci="passed", unit_tests="unavailable")
    ask = _approved(repo)
    _record(repo, unit_tests="failed")
    code, said = _merge(repo, "--force", "--approval", ask)
    assert code == 3 and not _landed(repo), said


def test_a_failed_ci_is_refused_even_with_an_approval(repo):
    """The operator's rule stands: nothing overrides a failed ci."""
    _setup(repo)
    _record(repo, ci="unavailable", unit_tests="passed")
    ask = _approved(repo)
    _record(repo, ci="failed")
    for more in ((), ("--force", "--approval", ask), ("--force", "--approval", "request")):
        code, said = _merge(repo, *more)
        assert code == 3 and "ci failed" in said and "no approval lands it" in said, said
    code, out, err = run_cli(repo, "merge", "T1", "--force")  # nor does a person's --force
    assert code == 3 and "ci failed" in out + err, out + err
    asks = asks_of(fold(EventLog(repo).read_all(), strict=False))
    assert list(asks) == [ask], "and it files no request that nobody could use"
    assert not _landed(repo)
