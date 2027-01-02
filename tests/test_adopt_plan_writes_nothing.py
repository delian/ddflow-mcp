"""Badopt-plan-writes: `adopt --plan` ignored the flag without `--refresh-docs` and did the whole adoption."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import run_cli

from ddflow import api as A
from ddflow.api.setup import Adoption

#: ddflow's own git-ignored records of a command: its log and its index.
RECORDS = (".ddflow/local/", ".ddflow/index.db", ".ddflow/events/")


def _files(repo: Path) -> dict[str, bytes]:
    found = {p.relative_to(repo).as_posix(): p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    return {k: v for k, v in found.items() if not k.startswith(RECORDS)}


@pytest.mark.parametrize("more", [(), ("--agents", "claude")], ids=["every-agent", "claude"])
def test_a_plan_of_a_first_adoption_is_refused_and_writes_nothing(repo: Path, more):
    before = _files(repo)
    code, out, err = run_cli(repo, "adopt", "--plan", *more)
    assert _files(repo) == before, sorted(set(_files(repo)) - set(before))
    assert code == 3, out + err
    assert "--refresh-docs" in out + err and "nothing was written" in out + err


def test_an_adopted_project_is_not_written_either(repo: Path):
    assert run_cli(repo, "adopt", "--agents", "claude")[0] == 0
    (repo / "AGENTS.md").write_text("# Mine\n")
    before = _files(repo)
    assert run_cli(repo, "adopt", "--plan")[0] == 3
    assert _files(repo) == before


def test_the_api_that_mcp_calls_refuses_it_too(repo: Path):
    before = _files(repo)
    got = A.setup.setup(repo, Adoption(agents="claude", plan=True))
    assert got.exit == 3 and _files(repo) == before


def test_the_plan_of_a_refresh_writes_nothing_and_says_so(repo: Path):
    assert run_cli(repo, "adopt", "--agents", "claude")[0] == 0
    (repo / "AGENTS.md").write_text("# Mine\n")
    before = _files(repo)
    code, out, err = run_cli(repo, "adopt", "--refresh-docs", "--plan")
    assert code == 0 and "would append the managed block to AGENTS.md" in out, out + err
    assert _files(repo) == before
    assert "nothing was written" in out
    assert "refreshed" not in out


def test_the_refresh_itself_still_says_what_it_did(repo: Path):
    assert run_cli(repo, "adopt", "--agents", "claude")[0] == 0
    _code, out, _err = run_cli(repo, "adopt", "--refresh-docs")
    assert "Driver docs and rules refreshed" in out and "nothing was written" not in out
