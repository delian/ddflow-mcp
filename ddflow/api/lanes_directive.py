"""`ddflow lanes directive`: record the prompt a lane was launched with (RS-lane-directive-record).

A person or coordinator that launches a harness subagent records its assignment here, so a
restart that wipes the scratch files still leaves `ddflow handoff` RESUME able to print the
exact resume prompt. The one write: a `session.note` of source ``directive`` (redacted, cut at
``[handoff_pack] max_directive_bytes``) linked to the lane's item and lease. It starts nothing.
"""

from __future__ import annotations

from pathlib import Path

from ..core import outcome as O
from ..core import provenance as PV
from ..services import lane_directive as LD
from ..services import lanes as LN
from ..services import sessions as S
from ..services import transcripts as TR
from ._base import _load


def _read(path: str, cap: int) -> tuple[str, str]:
    """(text, error): the first ``cap`` bytes of ``path``, undecodable bytes replaced."""
    try:
        with Path(path).expanduser().open("rb") as fh:
            return fh.read(cap).decode("utf-8", errors="replace"), ""
    except OSError as exc:
        return "", f"cannot read {path!r}: {exc.strerror or exc}"


def _link(st, lane: str, item: str) -> tuple[str, str]:
    """(item, lease event) the directive is linked to: the named item, else the lane's only
    unfinished one; the lease only while ``lane`` holds it."""
    if item:
        held = st.items.get(item)
    else:
        mine = [
            i for i in st.items.values() if i.lease and i.lease.holder == lane and not i.terminal
        ]
        held = mine[0] if len(mine) == 1 else None
        item = held.id if held else ""
    ls = held.lease if held else None
    return item, (ls.event if ls and ls.holder == lane else "")


def lane_directive(
    repo: Path,
    lane: str,
    text: str = "",
    *,
    text_file: str = "",
    item: str = "",
    agent_id: str = "",
    brief: str = "",
    agent: str = "",
) -> O.Outcome:
    """Record ``lane``'s launch directive; ``text`` or the first bytes of ``text_file``."""
    kind = "lanes.directive"
    if not lane.strip():
        return O.failed(kind, "a lane name is required: `ddflow lanes directive <lane> ...`")
    if text_file and not text:
        log, cfg, st = _load(repo, agent)
        # bounded read: the knob cuts what is kept; this bounds what is read (4 bytes a character)
        text, err = _read(text_file, 4 * int(cfg.handoff_pack.max_directive_bytes) + 1024)
        if err:
            return O.failed(kind, err)
    else:
        log, cfg, st = _load(repo, agent)
    if not text.strip():
        return O.failed(kind, "the directive text is empty: pass --text or --text-file")
    held = st.items.get(item) if item else None
    if not item:  # the lane's own unfinished item, when it holds exactly one
        mine = [
            i for i in st.items.values() if i.lease and i.lease.holder == lane and not i.terminal
        ]
        held = mine[0] if len(mine) == 1 else None
        item = held.id if held else ""
    lease = held.lease.event if held and held.lease and held.lease.holder == lane else ""
    sid, _how = S.resolve(log, "")
    data = LD.record(
        log, cfg, sid, lane, text, item=item, lease=lease, agent_id=agent_id, brief=brief
    )
    shown = f"directive for {LN.safe(lane)} recorded" + (f" (item {LN.safe(item)})" if item else "")
    if data["cut"]:
        shown += (
            f", cut at [handoff_pack] max_directive_bytes ({cfg.handoff_pack.max_directive_bytes})"
        )
    return O.ok(
        kind,
        lane=lane,
        item=item,
        lease=lease,
        cut=data["cut"],
        text=shown,
        brief="",
        view="directive",
    )


def brief_section(repo: Path, cfg, events, lane: str) -> str:
    """What the lane was told, for `lanes brief`: the recorded launch directive, else the prompt in
    the harness transcript (unverified), else nothing. Fenced as data; empty when neither exists."""
    d = LD.latest(events, cfg).get(PV.clean(lane))
    if d:
        fenced = PV.fence(
            "directive", d["id"][:12], d["text"], PV.Origin(PV.AGENT, d["by"], ""), inline=False
        )
        return f"\nLaunch directive recorded {d['at']}:\n{fenced}\n"
    if not cfg.handoff_pack.transcript_fallback:
        return ""
    got = TR.find(cfg, lane, repo=Path(repo))
    if not got.ok:
        return ""
    fenced = PV.fence(
        "transcript", got.agent_id, got.text, PV.Origin(PV.AGENT, "harness-transcript", ""),
        inline=False,
    )  # fmt: skip
    return f"\nLaunch prompt from the harness transcript {got.file} (unverified):\n{fenced}\n"
