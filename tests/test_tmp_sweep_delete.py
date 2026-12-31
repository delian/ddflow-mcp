"""TMP-sweep-foreign-file: a run in which the look before its removal meets something of another user stays, and
the output names it. The look asks about every entry anyway; there is no walk for it alone."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_tmp_sweep import GONE, LATER, RULE, _run, _sweep, _whys, needs_proc, root  # noqa: F401

from ddflow.adapters import procscan
from ddflow.services import tmpleft as TL
from ddflow.services import tmproot as TR


def _theirs(monkeypatch, name: str, from_look: int = 1) -> None:
    """The entry ``name`` belongs to another user, from the ``from_look``-th question about it on."""
    real, asked = Path.lstat, []

    def lstat(self: Path):
        st = real(self)
        if self.name != name:
            return st
        asked.append(1)
        return type(st)([*st[:4], st.st_uid + 1, *st[5:]]) if len(asked) >= from_look else st

    monkeypatch.setattr(Path, "lstat", lstat)


@needs_proc
@pytest.mark.parametrize("name", ["f", "deep"], ids=["a file", "a folder"])
@pytest.mark.parametrize("from_look", [1, 2], ids=["at the look", "when it is held"])
def test_a_run_with_something_of_another_user_stays_and_it_is_named(
    root,  # noqa: F811
    monkeypatch,
    name,
    from_look,
):
    run = _run(root, "old", mark=None)
    _theirs(monkeypatch, name, from_look)
    got = _sweep(root, apply=True)
    monkeypatch.undo()
    assert (run / "deep" / "f").exists() and not got.removed and not got.failed
    where = "deep/f" if name == "f" else "deep"
    assert f"it holds something of another user: {where}" in _whys(got)


@needs_proc
def test_a_lane_that_cleans_itself_keeps_it_too(root, monkeypatch):  # noqa: F811
    run = _run(root, "me", mark=None)
    _theirs(monkeypatch, "f")
    _removed, kept = TR.clean_lane(root.parent, root / "me", RULE, now=LATER, quiet_after_s=1.0)
    monkeypatch.undo()
    assert run.exists() and "another user: deep/f" in kept[0]["why"]


@needs_proc
def test_a_run_whose_owner_is_gone_is_not_looked_through_for_it(root, monkeypatch):  # noqa: F811
    """On purpose: no walk is made for this alone (`tmpleft.leftovers`)."""
    run = _run(root, "old", mark=GONE)
    _theirs(monkeypatch, "f")
    assert _sweep(root, apply=True).removed and not run.exists()


@needs_proc
def test_it_is_seen_too_where_nobody_can_say_who_we_are(root, monkeypatch):  # noqa: F811
    """No process table to ask: that was once taken for "nobody asks", and the run went."""
    run = _run(root, "old", mark=None)
    _theirs(monkeypatch, "f")
    monkeypatch.setattr(procscan, "own_uid", lambda *_a: -1)
    got = _sweep(root, apply=True)
    monkeypatch.undo()
    assert (run / "deep" / "f").exists() and not got.removed and "deep/f" in _whys(got)


@needs_proc
def test_a_run_that_is_another_users_as_a_whole_stays_too(root, monkeypatch):  # noqa: F811
    """The measure is the lane's folder, which is ours: nobody has to be asked who we are."""
    run = _run(root, "old", mark=None)
    _theirs(monkeypatch, "pytest-0")
    got = _sweep(root, apply=True)
    monkeypatch.undo()
    assert run.exists() and not got.removed and f"{TL.FOREIGN}: ." in _whys(got)
