"""What ended lanes left in their temp folders: the look at all of them, and the removal (`ddflow cleanup
--tmp`, with --apply). A lane tidies up its own folder alone, so what an ended one left stayed for good.

What may go is the rule of `tmpleft`, the one a lane cleans its own folder by. On top of it: only the
folders of lanes that have ended, which is asked again right before each removal. A lane nobody can judge
counts as live. A pass ends in a bounded time and says so; the next one goes on, as nothing but the
folders themselves says what is left."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ..adapters import procscan
from ..adapters.clock import DEFAULT as CLOCK
from ..config import Config
from ..core.model import State
from ..infra import harness_identity as HI
from ..infra import worktree as _W
from . import tmpleft as TL
from . import tmproot as TR
from .lanes import registry as REG
from .tmpcache import TooMuch
from .tmpleft import GONE, remove  # noqa: F401
from .tmproot_usage import counted, is_folder

#: Folders of the temp root that are no lane's: the package caches, those on their way out, the sockets.
_SHARED = ("cache", "s")
_CACHE_GONE = "cache.gone-"


#: What is named when it is about all of a lane's folder.
WHOLE = "(the whole folder)"
NO_TIME = "there was no time to look at any folder"


class CannotTell(Exception):
    """Which lanes live cannot be said; the message says why."""


@dataclass
class LaneLeft:
    """One lane's folder: what may go, what stays and why, and the bytes of what may go."""

    lane: str
    goes: list[str] = field(default_factory=list)
    kept: list[dict[str, str]] = field(default_factory=list)
    bytes: int = 0
    measured: bool = True  #: ``bytes`` is all of it, not only what there was time to count

    def row(self) -> dict[str, object]:
        return {
            "lane": self.lane,
            "count": len(self.goes),
            "goes": self.goes,
            "bytes": self.bytes,
            "measured": self.measured,
            "kept": self.kept,
        }


@dataclass
class Sweep:
    lanes: list[LaneLeft] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    unknown: str = ""  #: why it could not be said which lanes have ended ("" when it could)
    failed: int = 0  #: removals that were tried and left something
    whole: bool = True  #: every folder was looked at, and measured or removed, in the time given


Live = Callable[[], Mapping[str, str]]


def _folders(root: Path, only: str | None, each: Callable[[], None]) -> list[Path]:
    """The folders in ``root``, or the one called ``only``. ``each`` is called at every entry."""
    if only is not None:
        return [root / only] if has_folder(root, only) else []
    try:
        names = sorted(counted(root.iterdir(), each))
        return [d for d in counted(iter(names), each) if is_folder(d)]
    except FileNotFoundError:  # no such root
        return []
    except OSError as exc:
        raise CannotTell(f"{root} cannot be read") from exc


def has_folder(root: Path, name: str) -> bool:
    """Is ``name`` the plain name of a folder directly in ``root``? No name, however written, leads out."""
    if name in ("", ".", "..") or "\0" in name or Path(name).name != name:
        return False
    try:
        return is_folder(root / name)
    except OSError as exc:
        raise CannotTell(f"{root} cannot be read") from exc


def _is_shared(name: str) -> bool:
    return name in _SHARED or name.startswith(_CACHE_GONE)


def sweep(
    repo: Path,
    root: Path,
    scratch: TL.ScratchRule,
    *,
    live: Live,
    now: float,
    quiet_after_s: float,
    limit_s: float,
    apply: bool,
    only: str | None = None,
) -> Sweep:
    """Look at every lane's folder under ``root`` for at most about ``limit_s`` seconds; with ``apply``
    remove what may go (one removal is never cut short for the time). ``live`` gives the live lanes by the
    name of their folder, with why; it is asked once for the look, and before every removal. ``only``: the one folder
    to look at, by its name."""
    this = _Pass(repo, scratch, live, now, quiet_after_s, CLOCK.monotonic() + limit_s, apply)
    at_first: Mapping[str, str] = {}
    folders: list[Path] = []
    try:
        folders = _folders(root, only, this.each)
        at_first = live()
    except CannotTell as exc:
        this.got.unknown = f"nobody can say which lanes have ended: {exc}"
    except TooMuch:
        this.got.unknown, this.got.whole = NO_TIME, False
    unknown = this.got.unknown
    # every folder is listed before any is looked through: that is cheap, and names them all
    found = [(d, this.listed(d)) for d in folders]
    if found and not unknown and all(listed is None for _d, listed in found):
        this.got.unknown = NO_TIME
    this.got.whole = this.got.whole and all(listed is not None for _d, listed in found)
    for folder, listed in found:
        this.folder(folder, listed, unknown or at_first.get(folder.name, ""))
    if this.got.removed:
        _W.git(repo, "worktree", "prune")
    this.got.lanes.sort(key=lambda x: (-x.bytes, x.lane))
    return this.got


@dataclass
class _Pass:
    """One pass over the folders of ended lanes."""

    repo: Path
    scratch: TL.ScratchRule
    live: Live
    now: float
    quiet_after_s: float
    end: float
    apply: bool
    got: Sweep = field(default_factory=Sweep)

    def over(self) -> bool:
        return CLOCK.monotonic() > self.end

    def each(self) -> None:
        if self.over():
            raise TooMuch

    def alive(self, lane: str) -> str:
        """Why the folder of ``lane`` is not to be touched now, "" when the lane has ended."""
        try:
            return self.live().get(lane, "")
        except CannotTell as exc:
            self.got.unknown = f"nobody can say which lanes have ended: {exc}"
            return self.got.unknown

    def listed(self, folder: Path) -> TL.Listed | None:
        """What is in ``folder``, None when there was no time to list it."""
        try:
            return TL.list_lane(folder, self.scratch, self.each)
        except TooMuch:
            return None

    def folder(self, folder: Path, listed: TL.Listed | None, why: str) -> None:
        """One folder: ``why`` it is not to be touched, "" when its lane has ended."""
        lane = LaneLeft(folder.name)
        if _is_shared(folder.name):
            why = why or "a shared folder of ddflow has this name"
        if listed is None:
            lane.kept.append({"name": WHOLE, "why": why or "not looked through: no time left"})
        elif not why:
            self.ended(folder, listed, lane)
        elif listed:
            lane.kept.append({"name": WHOLE, "why": why})
        if lane.goes or lane.kept:
            self.got.lanes.append(lane)

    def ended(self, folder: Path, listed: TL.Listed, lane: LaneLeft) -> None:
        """Count, or remove, what may go from ``folder``."""
        for left in TL.leftovers(
            folder,
            self.scratch,
            now=self.now,
            quiet_after_s=self.quiet_after_s,
            each=self.each,
            listed=listed,
        ):
            if left.why:
                lane.kept.append({"name": left.name, "why": left.why})
                self.got.whole = self.got.whole and not left.unseen
            elif self.apply:
                self.take(folder, left, lane)
            else:
                self.count(left, lane)

    def count(self, left: TL.Left, lane: LaneLeft) -> None:
        try:
            size = TL.size_of(left, self.each)
        except TooMuch:
            return self.later(left, lane)
        lane.goes.append(left.name)
        lane.bytes += size or 0
        lane.measured = lane.measured and size is not None  # None: it cannot be read
        return None

    def later(self, left: TL.Left, lane: LaneLeft) -> None:
        lane.goes.append(left.name)
        lane.measured = self.got.whole = False

    def take(self, folder: Path, left: TL.Left, lane: LaneLeft) -> None:
        """Remove ``left``, unless the time is over or it, or its lane, has come to life since the look."""
        if self.over():
            return self.later(left, lane)
        # once nobody could tell who lives, nothing more goes in this pass
        if why := self.got.unknown or self.alive(folder.name) or TL.in_use(left):
            lane.kept.append({"name": left.name, "why": why})
            return None
        try:
            self.each()  # those questions may have taken the rest of the time
            stays = remove(
                self.repo, folder, left, self.scratch, self.each, lambda: self.alive(folder.name)
            )
        except TooMuch:
            return self.later(left, lane)
        if stays is None:
            self.got.removed.append(f"{folder.name}/{left.name}")
            return None
        lane.kept.append({"name": stays.name, "why": stays.why})
        if stays.why == TL.NOT_REMOVED:
            lane.goes.append(stays.name)
            lane.measured = False
            self.got.failed += 1
        return None


def live_lanes(
    repo: Path, cfg: Config, st: State, shards: list[Path], me: str, *, quiet_after_s: float
) -> dict[str, str]:
    """The lanes that have not ended, by the name of their folder, with why: a live lease, a lane record or
    a declared harness that runs, a process working in the folder, or an event written in the last
    ``quiet_after_s``. `CannotTell` when one of these cannot be read."""
    now = CLOCK.wall()
    said = [(me, "it is your own lane's: `ddflow work tmp --clean` cleans it")]
    said += [
        (it.lease.holder, f"its lane holds the lease on {it.id}")
        for it in st.items.values()
        if it.lease is not None and it.lease.live(now, cfg.lease.grace_s)
    ]
    said += _running(repo, now)
    said += _wrote_since(shards, now - quiet_after_s)
    live = _worked_in(TR.shared_root(repo, cfg).resolve())
    for agent, why in reversed(said):  # the first of them is the one that is said
        if agent:
            live[TR.lane_name(agent)] = why
    return live


def _running(repo: Path, now: float) -> list[tuple[str, str]]:
    entries, whole = REG.entries_checked(repo)
    if not whole:
        raise CannotTell("not every lane record can be read")
    declared = HI.running(repo)
    if declared is None:
        raise CannotTell("the declared agents cannot be read")
    up = [e for e in entries if REG.live(e, now) or (e.lane_pid and REG.J.alive(e.lane_pid))]
    return [(name, "its lane runs") for e in up for name in (e.lane, e.holder)] + [
        (name, "the agent of its lane runs") for name in sorted(declared)
    ]


def _wrote_since(shards: list[Path], since: float) -> list[tuple[str, str]]:
    out = []
    for shard in shards:
        try:
            if shard.stat().st_mtime >= since:
                out.append((_agent_of(shard), "its lane wrote to the event log lately"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            raise CannotTell(f"{shard.name} cannot be read") from exc
    return out


def _agent_of(shard: Path) -> str:
    """The agent whose log ``shard`` is: in its lines, as the name of the file may be a shortened one."""
    with shard.open(encoding="utf-8") as lines:
        first = json.loads(next(lines, "{}"))
    if not isinstance(first, dict):
        raise ValueError("its first line is no event")
    return str(first.get("agent") or shard.stem)


def _worked_in(root: Path) -> dict[str, str]:
    """The folders below ``root`` that a process has as its working directory or names in its command. One
    that hides its directory (the login session's own, ssh-agent) and names none is not seen: there is
    one on every host, so to stop for it would be to stop always."""
    if not procscan.available():
        raise CannotTell("there is no process table to read here")
    below, live = f"{root}/", {}
    for p in procscan.snapshot():
        for text in (p.cwd, *p.argv):
            lane = text.partition(below)[2].partition("/")[0]
            if lane:
                live[lane] = f"process {p.pid} ({p.comm}) works in it"
    return live
