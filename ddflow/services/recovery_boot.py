"""The restart fact for `ddflow health`: did the machine restart, and what did it take (RS-restart-finding).

`infra.worktree.observe_boot` notices a changed boot id and KEEPS the previous and current id with the
time (`restart.json`; the boot marker itself only ever holds the current id, so a later reader of
that alone sees "no change"). This turns that record into the plain `core.health.Restart` fact the
judge reads, and adds what ddflow alone knows: the /tmp files a running lane's recorded launch
directive named (its brief) that are gone now. Every list is capped by ``[restart] lanes_max``.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from ..config import Config
from ..core import health as H
from ..core import provenance as PV
from ..core.events import Event
from ..infra import worktree as W
from . import lane_directive as LD
from . import workdir as WD


def _vanished(cfg: Config, events: Sequence[Event], holders: Iterable[str]) -> tuple[str, ...]:
    """The recorded launch briefs of lanes holding a lease that sit under the temporary directory
    (where a restart wipes them) and no longer exist."""
    briefs = LD.latest(events, cfg)
    pairs = [(h, str(briefs.get(PV.clean(h), {}).get("brief", ""))) for h in set(holders)]
    gone: list[str] = []
    for _lane, path in sorted(pairs, key=lambda p: p[1]):
        if (
            path
            and path not in gone
            and WD.tmp_notes(cfg, [("x", path)])
            and not Path(path).exists()
        ):
            gone.append(path)  # once per path, however many lanes name it
    return tuple(gone)


def fact(
    repo: Path,
    cfg: Config,
    now: float,
    events: Sequence[Event],
    holders: Iterable[str] = (),
) -> H.Restart | None:
    """The restart this boot began, or None: looks at the boot id (recording a change as it sees it,
    stamped ``now``) and reads the kept record; a record that does not describe the CURRENT boot
    (hand-edited, or from before a later restart that was not seen) is not offered."""
    info: dict[str, Any] = W.observe_boot(repo, now=now)
    cur = str(info.get("boot_id") or "")
    rec = W.restart_record(repo)
    if not cur or not rec or rec.get("boot_id") != cur:
        return None
    try:
        detected = float(rec.get("detected_at") or 0.0)
        booted = float(rec.get("boot_time") or 0.0)
    except (TypeError, ValueError):
        return None
    return H.Restart(
        previous=str(rec["previous"]),
        boot_id=cur,
        detected_at=detected,
        boot_time=booted,
        window_s=float(cfg.restart.window_s),
        lanes_max=int(cfg.restart.lanes_max),
        vanished=_vanished(cfg, events, holders),
    )
