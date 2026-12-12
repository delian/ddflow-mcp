"""A fix of a red lands when the failing set after is the known-red set minus its targets.

Bb5f5792407: the standalone proof held a fix for a red ratchet on the other known reds its
change reaches, so no red could be fixed while another was open. For a fix item the tests it
declares (its globs) must pass; a known red (same failure text) elsewhere does not hold it; a
failure that is new, or a declared target still red, does.

Real git, real pytest, temporary repositories; no network.
"""

from __future__ import annotations

from pathlib import Path

from conftest import run_cli
from helpers import git as _git
from test_main_red_standalone import (
    FILES,
    PYTEST,
    _commit_files,
    _record,
)

from ddflow.config import Config
from ddflow.services import baseline_store as BS
from ddflow.services import red_proof as RP
from ddflow.services.gates import runner as G
from ddflow.services.gates.defs import GateDef

TARGET = "tests/test_red.py"
OTHER = "tests/test_other_red.py"
RED_FILES = {
    # red until the fix sets VALUE to 5
    TARGET: "from pkg import shared\n\n\ndef test_red():\n    assert shared.VALUE == 5\n",
    # red before and after, for a reason the change does not touch, and it imports shared
    OTHER: "from pkg import shared\n\n\ndef test_other():\n    assert 0, shared.VALUE * 0\n",
}
FIX = {"pkg/shared.py": "VALUE = 5\n"}


def _text(repo: Path, path: str) -> dict[str, str]:
    ran = G.run_command_gate(
        GateDef(id="measure", command=f"{PYTEST} {path}"), repo, cfg=Config.load(repo)
    )
    return {k: str(v) for k, v in (ran[1].get("failed_reasons") or {}).items()}


def _known_red(repo: Path) -> tuple[str, dict[str, str]]:
    """A repository whose head is red with two known reds: ``(head sha, failing id -> text)``."""
    run_cli(repo, "init")
    run_cli(repo, "config", "gate.unit_tests.command", PYTEST)
    first = _commit_files(repo, {**FILES, **RED_FILES}, "sources")
    _record(repo, first, {})
    head = _commit_files(repo, {"base.md": "base\n"}, "base")
    failing = {**_text(repo, TARGET), **_text(repo, OTHER)}
    _record(repo, head, failing)
    return head, failing


def _prove(
    repo: Path,
    known: tuple[str, dict[str, str]],
    files: dict[str, str],
    declared: tuple[str, ...] | None,
) -> RP.Proof:
    cfg = Config.load(repo)
    head, red = known
    _git(repo, "checkout", "-q", "-b", "fixbranch")
    source = _commit_files(repo, files, "fix")
    _git(repo, "checkout", "-q", "-")
    return RP.prove(
        repo,
        cfg,
        source_sha=source,
        target_sha=head,
        red_ids=list(red),
        red_digests={i: BS.digest_of(t) for i, t in red.items()},
        declared=declared,
    )


def test_a_fix_lands_over_another_known_red_it_reaches(repo: Path) -> None:
    head = _known_red(repo)
    proof = _prove(repo, head, FIX, declared=(TARGET,))
    assert proof.ok, proof.text()
    assert f"{OTHER}::test_other" in proof.tolerated


def test_without_declared_targets_the_reached_known_red_still_holds(repo: Path) -> None:
    head = _known_red(repo)
    proof = _prove(repo, head, FIX, declared=None)
    assert not proof.ok and f"{OTHER}::test_other" in proof.already_red


def test_a_declared_target_that_stays_red_holds(repo: Path) -> None:
    head = _known_red(repo)
    proof = _prove(repo, head, {"pkg/shared.py": "VALUE = 4\n"}, declared=(TARGET,))
    assert not proof.ok and f"{TARGET}::test_red" in proof.failing


def test_a_new_failure_still_holds_a_fix(repo: Path) -> None:
    head = _known_red(repo)
    files = {**FIX, "tests/test_new.py": "def test_new():\n    assert 0\n"}
    proof = _prove(repo, head, files, declared=(TARGET,))
    assert not proof.ok and "tests/test_new.py::test_new" in proof.failing
