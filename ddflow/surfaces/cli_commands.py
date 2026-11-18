"""Command implementations that used to live inline in `cli.py`.

`cli.py` keeps `main()`, the global options and the registration; a command group's
parser lives in its own module in `surfaces/parsers/`. These five command functions
served directly by the parser modules moved here so `cli.py` stays small
(B-split-cli-parser). They are re-imported by `cli.py`, so `from ..cli import cmd_approve`
and every other call site are unchanged.
"""

from __future__ import annotations

import os
import sys

from ..api import items as A_ITEMS
from ..api import loops as _loops
from ..api import progress as _progress
from ..api import surf_setup as SS
from ..core import clock
from ..core import progress as PR
from ..core.model import fold
from ..core.outcome import FAIL, NOTHING, OK
from .context import Ctx, _require_item
from .declared.queue import item_edit
from .render import emit_json
from .update_message import update_message


def cmd_item_update(a, c: Ctx) -> int:
    # Through the api, like `ddflow_update` -- this wrote the event itself, so a field
    # the api validates (a release line that does not exist) went unchecked here.
    out = A_ITEMS.update(
        c.repo,
        a.id,
        item_edit(
            {
                **vars(a),
                # Relative to where the caller stands, like any path typed in a shell.
                # An empty value stays empty, for the api to refuse: abspath("") is the cwd.
                "worktree": a.worktree and os.path.abspath(a.worktree),
            }
        ),
        agent=c.requested_agent,
    )
    if out.exit != OK:
        print(out.reason, file=sys.stderr)
        return out.exit
    msg = update_message(a.id, out.data)
    c.out(msg, out.body(("id", "changed", "globs_dropped", "globs_withheld", "needs_dropped")))
    return OK


def cmd_approve(a, c: Ctx) -> int:
    """A person clears, or refuses, a human-approval gate.

    CLI ONLY, on purpose, and `surfaces/exemptions.py` records the exemption with its
    reason (`tests/test_mcp_parity.py` enforces it). A human checkpoint an agent can satisfy through the MCP surface is not a
    human checkpoint — it is a second `gate record` with a longer name.
    """
    # `_require_item` FIRST, like every sibling. Without it `approve` was the one
    # gate-writing path with no existence check: `_h_gate` folds through `_item`, which
    # CREATES an item for an unknown subject, so a typo'd id printed "approved", exited
    # 0, and materialised a phantom task carrying a human approval -- while the item the
    # operator meant to approve stayed unapproved. That is the exact opposite of what
    # this command is for.
    if _require_item(c, a.id) is None:
        return FAIL
    try:
        line = SS.approve_gate(
            c.log,
            c.cfg,
            a.id,
            a.gate,
            gates=c.gates,
            note=a.note or "",
            reject=bool(a.reject),
            reason=a.reason or "",
            requested_agent=c.requested_agent,
            approval=getattr(a, "approval", "") or "",
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return FAIL
    c.out(line, {"id": a.id, "gate": a.gate, "approved": not a.reject, "line": line})
    return OK


def cmd_progress(a, c: Ctx) -> int:
    """What work has actually been done, aggregated from the log."""

    out = _progress(c.repo, a.id or "")
    if out.exit == FAIL:
        print(out.reason, file=sys.stderr)
        return FAIL
    if c.json:
        # The ROW ARRAY, unchanged. `ddflow progress --json` has always emitted a list
        # and callers index it; the Outcome carries more, and the `payload` entry on the
        # MCP tool keeps that surface identical too.
        emit_json(out.data["rows"])
        return OK

    rows_d = out.data["rows"]
    if not rows_d:
        print("No work recorded yet.")
        return NOTHING
    # The TABLE renders from the wire rows -- no second fold. `summary()` carries every
    # column: counts for attempts/commits, seconds held, the holder list.
    print(f"{'item':<14} {'state':<10} {'att':>3} {'held':>9} {'gates':>5} {'commits':>7}  holders")
    for d in rows_d:
        secs = d["held_seconds"]
        held = clock.fmt_age(secs, places=1) if secs else "-"
        print(
            f"{d['item']:<14} {d['state']:<10} {d['attempts']:>3} {held:>9} "
            f"{d['gate_runs']:>5} {d['commits']:>7}  "
            f"{', '.join(sorted(set(d['holders']))) or '-'}"
        )
    if a.id:
        # The ONLY path that folds again, and only for one item. The per-attempt detail
        # (who held it, how it ended, gates passed and failed) is richer than the wire
        # summary, which flattens `attempts` to a count -- so this needs the objects and
        # the table above does not. Scoped to `--id` rather than paid on every call.
        events = c.log.read_all()
        rows = [r for r in PR.work(events, fold(events, strict=False)).values() if r.item == a.id]
        r = rows[0]
        print(f"\n{r.item} — {r.title}")
        for i, att in enumerate(r.attempts, 1):
            print(
                f"  attempt {i}: {att.holder} · {clock.fmt_age(att.seconds, places=1)} · "
                f"ended {att.ended_by or 'still open'} · "
                f"{att.gates_passed} passed / {att.gates_failed} failed"
            )
        for gate, outcomes in sorted(r.gate_outcomes.items()):
            print(f"  gate {gate:<14} {' -> '.join(outcomes)}")
    total = sum(d["held_seconds"] for d in rows_d)
    print(
        f"\n{len(rows_d)} item(s) · {total / 3600:.1f} agent-hours recorded · "
        f"{sum(d['commits'] for d in rows_d)} commit(s)"
    )
    return OK


def cmd_loops(a, c: Ctx) -> int:
    """Report circular references and runtime loops. Exit 2 when there are none.

    Renders the SAME `Outcome` the MCP surface returns, rather than computing a second
    view of the same answer. That is the B37 shape: one description of a result, two
    presentations derived from it — not two presentations kept in step by hand.
    """

    out = _loops(c.repo)
    if c.json:
        emit_json(out.data["findings"])
        return out.exit
    if not out.data["findings"]:
        print(
            f"No loops detected ({out.data['events']} events, "
            f"{out.data['items']} items).\nChecked: " + ", ".join(out.data["checked"]) + "."
        )
        return out.exit
    # Reconstructed from the dicts the Outcome already carries. Calling `PR.detect`
    # again here would re-read and re-FOLD the whole log for a second copy of an answer
    # already in hand -- turning one O(events) pass into two, on the surface whose
    # entire job is to render what the layer below computed.
    for f in (PR.LoopFinding(**d) for d in out.data["findings"]):
        print(f"\n{f.render()}")
    print(
        f"\n{out.reason}. Thresholds are [loops] knobs; `ddflow config --explain --filter loops`."
    )
    return out.exit


def cmd_mcp(a, c: Ctx) -> int:
    from ..surfaces.mcp import serve  # deferred: the MCP engine loads only for `ddflow mcp`

    # The caller's own start (--repo, DDFLOW_REPO or cwd), as ddflow-mcp passes it: without it every
    # called_from-aware tool treats the caller as standing in the primary (Bc1fe69741f).
    serve(c.repo, called_from=c._start)
    return OK
