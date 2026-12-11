"""Refuse to run when this process imported ddflow from a foreign lane's worktree.

``fix-B-cli-ran-code-from-another-lanes-worktree`` first put this guard in
``ddflow.surfaces.cli``, where its ``from ..infra import worktree`` and
``from ..services import install_info`` reached infra/services directly and broke the
surfaces-through-api contract. It lives here, in the api layer, where reaching
infra/services is allowed; the surface calls ``guard_foreign_launch`` through this module.
"""

from __future__ import annotations

import sys
from pathlib import Path

from ..config import Config
from ..core.outcome import FAIL, OK
from ..infra import worktree as W
from ..services import install_info as I
from ..services.tmproot import shared_root


def _deliberate_outside_launch(foreign: I.ForeignLaunch) -> bool:
    """A launcher put the tree on PYTHONPATH (or named it ``DDFLOW_LAUNCH_ROOT``) itself and
    the caller stands outside this checkout's family: the code was chosen on purpose and no
    lane of this checkout is running it by accident (a test's sandbox runs the tree under test
    from its own temp repository).

    Both halves are needed. A tree that came through the shared editable install is the
    redirect this guard exists for, and a caller inside the checkout (the primary, any lane)
    running another lane's tree by PYTHONPATH is still running another lane's code.
    """
    try:
        named = I.named_on_pythonpath(foreign.worktree) or I.named_launch_root(foreign.worktree)
        cfg = Config.load(foreign.primary)
        tmp_root = shared_root(foreign.primary, cfg)
        return named and not I.in_checkout_family(Path.cwd(), foreign.primary, tmp_root)
    except (OSError, ValueError):  # an unreadable or malformed config is no deliberate launch
        return False


def _callers_own_tree(foreign: I.ForeignLaunch) -> bool:
    """The import root is the caller's OWN worktree: the very tree this code came from is
    legitimate, not foreign. Identified by the linked worktree the caller stands in
    (``W.current``), which names a tree only when it sits on a branch. A DETACHED tree the
    caller stands IN is still their own — ``W.current`` reports it as "no adoptable worktree"
    because it has no branch to merge later, not because it is foreign — so the same
    membership is then read from the resolved ancestor chain, with no ``git`` round-trip, the
    one case the branch-requiring check cannot see (B8f627bb7fa). An import from a linked
    worktree while the caller's tree still cannot be told apart stays foreign (refused, not
    excused)."""
    try:
        own = W.current(Path.cwd())
    except Exception:
        own = None
    if own is not None:
        return own.path.resolve() == foreign.worktree.resolve()
    here = Path.cwd().resolve()
    want = foreign.worktree.resolve()
    return any(d == want for d in (here, *here.parents))


def would_run(foreign: I.ForeignLaunch) -> bool:
    """True when the guard would RUN the command over this import: the caller's own tree, or
    a deliberate outside launch (a test sandbox). Shared with ``pins``, whose regenerate
    must refuse exactly when this guard would (Bc28808f9c3) — only then would a transcript
    command pin the guard's own refusal instead of the real output."""
    if _callers_own_tree(foreign):
        return True
    return _deliberate_outside_launch(foreign)


def guard_foreign_launch() -> int:
    """The command's exit status: ``OK`` to run, ``FAIL`` after refusing a foreign import."""
    try:
        foreign = I.foreign_launch_root()
    except Exception:
        return OK
    if foreign is None:
        return OK
    if would_run(foreign):
        return OK
    try:
        healed = I.repoint_shared_editable(foreign.worktree, foreign.primary)
    except Exception:
        healed = False
    # Said only when files were rewritten (B585df26eb1): a refusal that changed nothing must
    # not send the caller looking for a rewrite that never happened, and names the remedy.
    after = (
        f"the shared editable install was reset to {I.normalise_path(foreign.primary)}"
        " — re-run the command"
        if healed
        else "the shared editable install was not changed; run it from your own tree"
        " (the worktree's .ddflow/local/bin/ddflow) or from the primary checkout"
    )
    print(
        f"ddflow: {I.FOREIGN_LAUNCH_REFUSAL}"
        f" {I.normalise_path(foreign.worktree)}, not the primary or your own tree; {after}",
        file=sys.stderr,
    )
    return FAIL
