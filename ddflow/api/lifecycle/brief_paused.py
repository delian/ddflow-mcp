"""The "Paused: resume here" block of `brief`: one fenced row per item an agent stepped away from."""

from __future__ import annotations

from ...core import provenance as PV
from ...core.budget import Budget
from ...services import pause_note as HO


def _shortened(text: str, room: int) -> str:
    """``text`` within ``room`` characters, said to be cut. Clamped: a share smaller than the
    row's own text makes ``room`` negative, and `text[:-n]` would keep nearly all of it."""
    cut = " ..."
    return text if len(text) <= room else text[: max(0, room - len(cut))].rstrip() + cut


def _paused_line(iid: str, p: dict, share: int, listed: int) -> str:
    """One paused item, within ``share`` characters, all of it fenced (the note is another
    agent's, why a commit failed is hook output) and shortened BEFORE the fence: the note comes
    first and gets a third, so it loses its end and never its start."""
    where = f"branch {p['branch']}" if p["branch"] else "no branch"
    if p["sha"]:
        where += f" at {p['sha'][:12]}"
    left = (
        f" {p['uncommitted']} file(s) NOT committed, still in {p['worktree']}: "
        f"{p['not_committed']}."
        if p["not_committed"]  # with no count too: an unreadable tree is not a clean one
        else ""
    )
    origin = PV.Origin(PV.AGENT, p["by"])
    head = f"- {iid}, paused by {PV.clean(p['by'])} ({p['at'][:16]}): "
    room = share - len(head) - len(PV.fence("note", iid, "", origin))
    said = f"{_shortened(p['note'], room // 3)}{HO.carry(p, listed=listed)} [{where}.{left}]"
    return head + PV.fence("note", iid, _shortened(said, room), origin)


def _paused_block(st, cfg, item: str, me: str) -> str:
    """Where agents stopped (`pause`, `stop`), "" when no item waits to be resumed.

    Leads the brief: the note is the first thing the next agent should read. An item
    someone else now holds is theirs to carry on; the focused item comes first, then the
    latest. Capped in rows and, like the reports block, at half of the budget."""
    rows = sorted(
        (
            (iid == item, it.paused["at"], iid)
            for iid, it in st.items.items()
            if it.paused
            and not it.removed
            and not it.terminal
            and (it.lease is None or it.lease.holder == me)
        ),
        reverse=True,
    )
    shown = rows[: cfg.lease.pause_brief_items]
    if not shown:
        return ""
    cap = Budget(cfg.session.brief_max_tokens, "tokens").chars // 2
    share = cap // (len(shown) + 1)  # one share over for the heading and the "more" line
    lines = [
        _paused_line(iid, st.items[iid].paused, share, cfg.lease.pause_listed_files)
        for _, _, iid in shown
    ]
    if len(rows) > len(shown):
        lines.append(f"- {len(rows) - len(shown)} more paused: `ddflow history --kind item.paused`")
    text = "## Paused: resume here\n\n" + "\n".join(lines) + "\n\n"
    return text if len(text) <= cap else text[:cap].rsplit("\n", 1)[0] + "\n\n"
