"""One owner for the refresh of main's stale pins (PIN-refresh-main).

When main moves, several pin files go stale together (golden snapshots, result schemas, the
setup transcript, the knowledge pin). Every lane that met the drift re-recorded it, each with
its own approval and its own commit. `ddflow pins refresh-main` makes the refresh one lane's
job: the lane takes this record, re-records what is stale, and releases it. A second caller is
refused and told the owner; the ci pins precheck reads the record to say that a pin is stale
ON MAIN (and whose refresh it is) apart from a pin this item made stale itself.

The record is machine-local (`.ddflow/local/pins-refresh-main.json`, git-ignored) and bounded
in time: it expires after `[pins].refresh_main_ttl_s`, so a lane that died holding it never
blocks the refresh for good. It is an honest-collision guard like the lease, not a signature.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..config import Config
from ..infra import worktree as W
from ..infra.fsio import atomic_write, file_lock

FILE = Path(".ddflow") / "local" / "pins-refresh-main.json"


@dataclass(frozen=True)
class Owner:
    """Who is refreshing the pins of main, at which commit of it, and what they found stale."""

    owner: str
    base: str
    sha: str
    started: float
    ttl_s: int
    stale: list[str] = field(default_factory=list)

    def expired(self, now: float) -> bool:
        return now >= self.started + self.ttl_s


@dataclass(frozen=True)
class Acquired:
    ok: bool
    owner: Owner | None = None
    reason: str = ""
    #: The caller already held the refresh (it came back to it), decided under the same lock
    #: that takes it, so two calls of one lane cannot both think they are the one coming back.
    returning: bool = False


def _load(repo: Path) -> Owner | None:
    """The record as written, or None when absent or damaged (a damaged record owns nothing)."""
    try:
        raw = json.loads((Path(repo) / FILE).read_text(encoding="utf-8"))
        if not all(isinstance(raw.get(k), str) and raw[k] for k in ("owner", "base", "sha")):
            return None  # a record without who/where is damaged, not an owner called "None"
        stale = raw.get("stale", [])
        return Owner(
            owner=str(raw["owner"]),
            base=str(raw["base"]),
            sha=str(raw["sha"]),
            started=float(raw["started"]),
            ttl_s=int(raw["ttl_s"]),
            stale=[s for s in stale if isinstance(s, str)] if isinstance(stale, list) else [],
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def read(repo: Path, cfg: Config, now: float | None = None) -> Owner | None:
    """The live owner of the refresh, or None (no record, or one past its ttl)."""
    held = _load(repo)
    if held is None or held.expired(CLOCK.wall() if now is None else now):
        return None
    return held


def _write(repo: Path, held: Owner) -> None:
    atomic_write(Path(repo) / FILE, json.dumps(asdict(held), indent=1, sort_keys=True) + "\n")


def owned_by(held: Owner) -> str:
    """The refusal a caller that is not the owner gets."""
    return (
        f"the refresh of main's pins is owned by {held.owner} (since commit "
        f"{held.sha[:12]} of {held.base}, expires after {held.ttl_s}s): wait for it "
        f"to finish, or ask {held.owner}"
    )


def acquire(
    repo: Path,
    cfg: Config,
    *,
    owner: str,
    base: str,
    sha: str,
    stale: list[str] | None = None,
    now: float | None = None,
) -> Acquired:
    """Take the refresh for ``owner``, or say who has it. The owner coming back to its own
    refresh takes it again (main may have moved while it waited for an approval): the record
    follows the new commit and restarts its ttl."""
    when = CLOCK.wall() if now is None else now
    path = Path(repo) / FILE
    with file_lock(path.with_suffix(".lock"), 30):
        held = read(repo, cfg, when)
        if held is not None and held.owner != owner:
            return Acquired(False, held, owned_by(held))
        mine = Owner(
            owner=owner,
            base=base,
            sha=sha,
            started=when,
            ttl_s=cfg.pins.refresh_main_ttl_s,
            stale=sorted(stale if stale is not None else (held.stale if held else [])),
        )
        _write(repo, mine)
    return Acquired(True, mine, returning=held is not None)


def note_stale(repo: Path, cfg: Config, owner: str, stale: list[str]) -> None:
    """Record which pins ``owner`` found stale on main (what other lanes' prechecks read)."""
    path = Path(repo) / FILE
    with file_lock(path.with_suffix(".lock"), 30):
        held = read(repo, cfg)
        if held is not None and held.owner == owner:
            _write(repo, Owner(**{**asdict(held), "stale": sorted(stale)}))


def release(repo: Path, owner: str) -> None:
    """Give the refresh up; another lane's record is left alone."""
    path = Path(repo) / FILE
    with file_lock(path.with_suffix(".lock"), 30):
        held = _load(repo)
        if held is not None and held.owner == owner:
            path.unlink(missing_ok=True)


def precheck_note(repo: Path, cfg: Config, *, base: str, stale: list[str]) -> str:
    """For the ci pins precheck: the stale pins (``stale``) split into main's (listed by the
    live owner at the commit ``base`` is at now) and this item's own. "" when there is no owner
    or main has moved since it looked, so nothing can be said about which drift is whose."""
    held = read(repo, cfg)
    if held is None or not held.stale:
        return ""
    head = W.rev(repo, base)
    if not head or head != held.sha:
        return ""
    mains = [n for n in stale if n in held.stale]
    if not mains:
        return ""
    own = [n for n in stale if n not in held.stale]
    text = (
        f"pins stale on main ({', '.join(mains)}): the refresh is owned by {held.owner}; do "
        "not re-record them in this item, merge main again once it has landed"
    )
    if own:
        text += (
            f". Stale because of this item ({', '.join(own)}): re-record them with "
            "`ddflow pins regenerate`, commit, and run ci again"
        )
    return text
