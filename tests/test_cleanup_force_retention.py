"""What `cleanup --force` moved into the salvage folder is kept for
`[worktree].salvage_keep_days`, listed by every `ddflow cleanup`, and removed by `--apply`
once it is older (CLN-force-any-worktree, operator answer Q8640ad2bcd).
"""

# ruff: noqa: F811 -- a test names the imported `proj` fixture as its argument
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import run_cli
from helpers import git as _g
from test_cleanup_force import (  # noqa: F401 -- `proj` and `_a_person` are fixtures
    REFUSED,
    _a_person,
    _approve,
    _ask_id,
    _claimed,
    _commit,
    _dry,
    _finish,
    _forced,
    _moved,
    _row,
    _saved,
    _state,
    proj,
)

from ddflow import api

DAY = 86400


def _salvaged(proj) -> Path:
    tree = _claimed(proj)
    _commit(tree)
    _finish(proj)
    out = _forced(proj)
    assert out.exit == 0, out.reason
    return _saved(out)


def _age(folder: Path, days: float) -> None:
    """Make the folder look saved ``days`` ago: the manifest's own stamp is what counts."""
    from datetime import UTC, datetime, timedelta

    at = datetime.now(UTC) - timedelta(days=days)
    manifest = json.loads((folder / "MANIFEST.json").read_text())
    manifest["saved_at"] = at.isoformat(timespec="seconds")
    (folder / "MANIFEST.json").write_text(json.dumps(manifest))


def _listed(proj) -> dict:
    out = api.cleanup(proj, agent="bot")
    return {row["name"]: row for row in out.data["salvage"]}


def test_every_cleanup_lists_what_is_in_salvage_and_when_it_goes(proj):
    folder = _salvaged(proj)
    row = _listed(proj)[folder.name]
    assert row["path"] == str(folder) and row["item"] == "T1"
    assert row["age_days"] == 0 and row["due"] is False and row["keep_days"] == 30
    code, out, _err = run_cli(proj, "cleanup", agent="bot")
    assert code == 0 and folder.name in out and "30 day" in out


def test_apply_removes_a_salvage_folder_older_than_the_rule_and_its_ref(proj):
    folder = _salvaged(proj)
    ref = "refs/ddflow/salvage/" + folder.name
    assert _g(proj, "rev-parse", ref)
    _age(folder, 31)
    assert _listed(proj)[folder.name]["due"] is True
    assert folder.exists(), "the report alone removes nothing"
    out = api.cleanup(proj, apply=True, agent="bot")
    assert not folder.exists(), out.data["performed"]
    assert any(folder.name in line for line in out.data["performed"])
    assert _g(proj, "for-each-ref", ref) == ""
    assert _g(proj, "rev-parse", "ddflow/T1"), "the branch is not salvage: it stays"


def test_apply_keeps_a_salvage_folder_that_is_not_old_enough(proj):
    folder = _salvaged(proj)
    _age(folder, 29)
    api.cleanup(proj, apply=True, agent="bot")
    assert (folder / "tree").exists()


def test_keep_days_is_a_knob_and_zero_keeps_everything(proj):
    folder = _salvaged(proj)
    _age(folder, 400)
    assert run_cli(proj, "config", "--set", "worktree.salvage_keep_days", "0")[0] == 0
    assert _listed(proj)[folder.name]["due"] is False
    api.cleanup(proj, apply=True, agent="bot")
    assert folder.exists()
    assert run_cli(proj, "config", "--set", "worktree.salvage_keep_days", "7")[0] == 0
    assert _listed(proj)[folder.name]["due"] is True


def test_a_folder_with_no_readable_manifest_is_listed_and_never_removed_by_rule(proj):
    folder = _salvaged(proj)
    (folder / "MANIFEST.json").write_text("not json")
    row = _listed(proj)[folder.name]
    assert row["due"] is False and row["age_days"] is None
    api.cleanup(proj, apply=True, agent="bot")
    assert folder.exists()


def test_a_due_folder_that_could_not_be_removed_fails_the_call(proj, monkeypatch):
    from ddflow.services.cleanup import salvage as SV

    folder = _salvaged(proj)
    _age(folder, 31)

    def read_only(path, **kw):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(SV.fsio, "rmtree", read_only)
    out = api.cleanup(proj, apply=True, agent="bot")
    assert out.exit == 1 and folder.exists(), out
    assert folder.name in out.reason and "could not be removed" in out.reason


def test_a_ref_that_could_not_be_dropped_is_not_reported_as_a_clean_removal(proj, monkeypatch):
    from ddflow.services.cleanup import salvage as SV

    folder = _salvaged(proj)
    _age(folder, 31)
    real = SV.W.git

    def git(cwd, *args, **kw):
        if args[:2] == ("update-ref", "-d"):
            return real(cwd, "update-ref", "--no-such-flag")
        return real(cwd, *args, **kw)

    monkeypatch.setattr(SV.W, "git", git)
    out = api.cleanup(proj, apply=True, agent="bot")
    assert out.exit == 1 and not folder.exists(), out
    assert "its ref" in out.reason


def test_the_cli_exits_1_when_a_due_folder_stays(proj):
    import os

    import pytest

    folder = _salvaged(proj)
    _age(folder, 31)
    stuck = folder / "tree" / "stuck"
    stuck.mkdir()
    (stuck / "f.txt").write_text("f\n")
    stuck.chmod(0o555)
    try:
        if os.access(stuck, os.W_OK):
            pytest.skip("this user writes a mode-0555 directory")
        code, _out, err = run_cli(proj, "cleanup", "--apply", agent="bot")
        assert code == 1 and folder.name in err, err
        assert (stuck / "f.txt").exists()
    finally:
        stuck.chmod(0o755)
