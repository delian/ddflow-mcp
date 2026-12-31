"""The progress report shown after every completion: where the whole queue stands, in a
few lines (`[session].progress_after_complete`, on by default).

The operator asked to always know the stage of the work without asking for it, at the
smallest token cost: counts and percentages from the folded state in one pass, no I/O,
and the next items the scheduler would offer.
"""

from __future__ import annotations

from ..config import PROGRESS_MODES, Config
from ..core import progress as PR
from ..core import schedule as S
from ..core.model import ABANDONED, DONE, State

MODES = PROGRESS_MODES  # declared beside the knob, where `Config.check` holds it
#: How many ready items the report names as next.
NEXT_SHOWN = 3


def _pct(done: int, total: int) -> str:
    # Floor, never round: 306/307 is 99%, not a 100% that claims nothing is left.
    return f"{done}/{total} ({100 * done // total if total else 100}%)"


def _live(st: State):
    return [it for it in st.live_items() if it.state != ABANDONED]


def _pct_of(n: PR.Tally) -> str:
    return _pct(n.done, n.live)


def _progress(st: State, items: list, tot: PR.Totals) -> str:
    """The `Progress:` line: tasks, bugs and phases done. The pairs are `core.progress.totals`'
    (the one owner `ddflow status` reads too), labelled as live tasks."""
    bugs = [b for b in st.bugs.values() if b.resolution != "invalid"]
    still = [b for b in bugs if b.open]
    severe = sum(b.severity in ("high", "critical") for b in still)
    phases = [it for it in items if it.kind == "phase"]
    # A phase counts its tasks at every depth, abandoned ones out of the total
    # (core.progress; Bb24939611d: direct children only missed every sub-task).
    closable = [p.id for p in phases if p.state != DONE and PR.phase_tally(st, p.id).complete]
    return (
        f"Progress: tasks {_pct(tot.live_done, tot.live)}"
        f" · bugs fixed {_pct(tot.bugs['fixed'], tot.bugs_live)}"
        + (f", {len(still)} open" + (f" ({severe} high)" if severe else "") if still else "")
        + f" · phases {_pct(tot.phases['done'], tot.phases_live)}"
        + (f", {len(closable)} ready to close" if closable else "")
        + " · live tasks"
        + (
            f", fix tasks included, {tot.abandoned} abandoned listed apart (`ddflow status`)"
            if tot.fix_in_headline
            else f", {tot.fix} fix tasks and {tot.abandoned} abandoned listed apart (`ddflow status`)"
        )
    )


def headline(st: State, cfg: Config) -> str:
    """The `Progress:` line alone, for a report that lays out the rest itself."""
    tot = PR.queue_totals(st, fix_in_headline=cfg.output.status_fix_tasks_in_headline)
    return _progress(st, _live(st), tot)


def report(
    st: State, cfg: Config, item: str = "", *, mode: str = "", plan: S.Plan | None = None
) -> str:
    """The block, or "" when the mode is off. `item` names the item just completed: its
    phase is the one shown as current. `plan` is the offer `next` would make (the caller
    asks `api.lifecycle.plan_for`, which a service may not import); without one the block
    plans the queue's shape alone, with no reservations and no parallelism limit."""
    mode = mode or cfg.session.progress_after_complete
    if mode == "off":
        return ""
    lines: list[str] = []
    if mode not in MODES:  # a typo must not silently turn the report off
        lines.append(
            f"(session.progress_after_complete = {mode!r} is not one of {'|'.join(MODES)})"
        )
        mode = "on"
    phase = PR.phase_of(st, item)
    if mode == "on":
        lines.append(headline(st, cfg))
    if phase:
        lines.append(f"Phase {phase}: {_pct_of(PR.phase_tally(st, phase))}")
    plan = plan if plan is not None else S.plan(st, cfg)
    ready = [it.id for it in plan.ready[:NEXT_SHOWN]]
    if ready:
        lines.append("Next: " + ", ".join(ready))
    elif plan.capped:  # ready work exists, only the parallelism cap holds it back
        lines.append(f"Next (when a slot frees): {', '.join(plan.capped[:NEXT_SHOWN])}")
    else:
        lines.append("Next: nothing ready")
    return "\n".join(lines)
