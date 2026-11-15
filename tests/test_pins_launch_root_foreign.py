"""B7eac858333: the unit_tests gate run from a linked worktree failed every pins test that
re-records pins from a sandbox repository in-process.

The suite imports the tree under test through ``sys.path`` (conftest) and declares it with
``DDFLOW_LAUNCH_ROOT``; the foreign-import refusal (``api.pin_files._foreign_import_refusal``)
read only ``PYTHONPATH`` as the "deliberate launch" signal, so a test running ``pins
regenerate`` from its own temp repository (cwd outside the checkout family) was refused as a
foreign import, and the gate was red in every lane for an environmental reason instead of a
failure of the work.
"""

from __future__ import annotations

from ddflow.api import pin_files as PF
from ddflow.services import install_info as I


def test_a_launch_root_declared_tree_is_not_refused_as_a_foreign_import(tmp_path, monkeypatch):
    """The conftest names the tree under test with ``DDFLOW_LAUNCH_ROOT``; running ``pins
    regenerate`` in-process from a sandbox outside the checkout family is then a deliberate
    launch, not a foreign import, so the refusal must not fire."""
    tree = tmp_path / "wt"  # the linked worktree the package was imported from
    primary = tmp_path / "primary"
    sandbox = tmp_path / "proj"
    sandbox.mkdir()
    monkeypatch.delenv("PYTHONPATH", raising=False)  # isolate to the launch-root signal alone
    monkeypatch.setenv("DDFLOW_LAUNCH_ROOT", str(tree))
    monkeypatch.chdir(sandbox)
    monkeypatch.setattr(PF.I, "foreign_launch_root", lambda: I.ForeignLaunch(tree, primary))
    assert PF._foreign_import_refusal() is None


def test_a_foreign_import_without_a_launch_root_declaration_still_refuses(tmp_path, monkeypatch):
    """The guard still protects the interactive route: with neither ``PYTHONPATH`` nor
    ``DDFLOW_LAUNCH_ROOT`` naming the tree, a foreign import refuses as before."""
    tree = tmp_path / "wt"
    primary = tmp_path / "primary"
    sandbox = tmp_path / "proj"
    sandbox.mkdir()
    monkeypatch.delenv("DDFLOW_LAUNCH_ROOT", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.chdir(sandbox)
    monkeypatch.setattr(PF.I, "foreign_launch_root", lambda: I.ForeignLaunch(tree, primary))
    out = PF._foreign_import_refusal()
    assert out is not None
    assert "refusing to regenerate pins" in out.reason
