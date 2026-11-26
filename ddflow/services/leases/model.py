"""Types shared by the lease submodules: the refusal error, one recovery finding,
and the ``Offer`` a refused claimant can be given instead of the item it asked for.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from ...core.model import State


class LeaseError(RuntimeError):
    """Raised when a lease cannot be acquired. Carries the blocking holder."""

    exit_code = 3  # REFUSED (`core.outcome.exit_for`): someone else holds it

    def __init__(
        self, msg: str, holder: str = "", item: str = "", alternatives: list[str] | None = None
    ) -> None:
        super().__init__(msg)
        self.holder, self.item = holder, item
        self.alternatives = alternatives or []


@dataclass
class Recovery:
    """One recoverable situation found by ``scan``."""

    item: str
    holder: str
    kind: str  # "expired_lease" | "orphan_worktree" | "stale_running"
    worktree: str = ""
    branch: str = ""
    dirty_files: int = 0
    unmerged_commits: int = 0
    age_s: float = 0.0
    advice: str = ""
    #: True = work found · False = measured clean · None = COULD NOT MEASURE.
    #: Three-valued on purpose. Collapsing "unknown" into "clean" made an unmeasurable
    #: worktree (broken gitdir, git absent, NFS stall) report "safe to remove" -- and
    #: `sweep(apply=True)` acts on exactly this flag.
    salvageable: bool | None = False
    #: Left unmeasured only because the READ-ONLY view hit ``lease.scan_view_trees_max``,
    #: after every higher-signal tree was measured -- still unknown (never swept), but the
    #: brief counts it quietly rather than as the "could not measure" alarm (Bfb4b6306d1).
    budget_capped: bool = False
    #: The tree is the HARNESS's (`Item.adopted`): the agent's own live working
    #: directory, which ddflow bound to the item and did not create. Never advised for
    #: removal -- `merge` refuses to delete one for the same reason (B930f5c6b7c).
    adopted: bool = False
    #: A stale `[worktree] base_ref` value (a CLI flag like ``--local``) read from the
    #: WORKTREE's OWN `.ddflow/config.toml`, which `claim`/`gate status` refuse to load.
    #: Empty means clean. Surfaced by `recover` and repaired by `recover --apply`
    #: (Bda0ba7b9eb); omitted from the wire when empty.
    stale_base_ref: str = field(default="", metadata={"omit_empty": True})
    #: Commits its branch is behind its base (`DriftReport.behind`); None = not measured.
    #: Filled only when the tree holds NO merge-ready commits (``unmerged_commits == 0``),
    #: where it feeds the stale-backlog auto-abandon triage (DX-orphan-auto-abandon).
    behind: int | None = None
    #: Of those behind commits, how many touch a code path (`DriftReport.code_behind`).
    #: 0 is a REAL answer ("behind only in event-log movement"), never "unknown".
    code_behind: int | None = None
    #: The resume-vs-restart verdict for folding the base back into this branch's HEAD,
    #: from `branchsync.merge_back`: ``up_to_date`` | ``superseded`` | ``clean`` |
    #: ``conflicts:<n>`` | ``unavailable`` (B909a5afe72). Empty means it was not computed
    #: (omitted from the wire); computed for a measurable tree that holds work.
    merge_back: str = field(default="", metadata={"omit_empty": True})
    #: Exact coherent tree identity captured by this measurement. Empty means unknown when
    # the tree exists, never permission for a stale plan to expire or abandon current work.
    head_sha: str = field(default="", metadata={"omit_empty": True})
    dirty_digest: str = field(default="", metadata={"omit_empty": True})


#: Who says what a refused claimant could take instead: `(state, item_id, holder, now)` ->
#: item ids. The scheduler's offer needs the repository (waiters' reservations, the load), which
#: this layer does not hold; the API that does passes it in.
Offer = Callable[[State, str, str, float], list[str]]
