"""Boot-id detection: has the machine rebooted since ddflow last looked?

``/proc/sys/kernel/random/boot_id`` changes once per boot. ddflow stores the last value it
saw in the machine-local ``.ddflow/local/boot`` file, so the first pass after a reboot can
tell -- on its own, without git or the log -- that every pid it recorded earlier is dead.

Linux only. Where ``/proc`` is absent nothing is recorded, ``boot_id()`` returns "" and
``observe_boot`` reports ``changed`` False rather than "no reboot": unknown is not no, and
the one error this detector must never make is to report a reboot from an unreadable marker
and license a post-reboot sweep that nothing caused (orphan-recovery.md research row e).
"""

from __future__ import annotations

import json
from pathlib import Path

from .. import fsio

#: The kernel rewrites this once per boot; every pid recorded before it is dead after it.
BOOT_ID_PROC = "/proc/sys/kernel/random/boot_id"
#: ``btime`` (the boot time, epoch seconds) is a line of this file.
STAT_PROC = "/proc/stat"
#: The restart record is a few short fields; a bigger file is not ours.
_RECORD_READ = 4096


def boot_id() -> str:
    """The current boot id, or "" when it cannot be read (not Linux, no /proc)."""
    try:
        return Path(BOOT_ID_PROC).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def boot_marker(repo: Path | str) -> Path:
    """Where the last-seen boot id is stored: ``.ddflow/local/boot`` (machine-local)."""
    return Path(repo) / ".ddflow" / "local" / "boot"


def stored_boot(repo: Path | str) -> str:
    """The boot id ddflow last saw for ``repo``, or "" when none was recorded."""
    try:
        return boot_marker(repo).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def boot_time() -> float:
    """The epoch second the machine booted at (``btime``), or 0.0 when it cannot be read."""
    try:
        for line in Path(STAT_PROC).read_text(encoding="utf-8").splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, UnicodeError, ValueError, IndexError):
        pass
    return 0.0


def restart_marker(repo: Path | str) -> Path:
    """Where the last restart is kept: ``.ddflow/local/restart.json`` (machine-local)."""
    return Path(repo) / ".ddflow" / "local" / "restart.json"


def restart_record(repo: Path | str) -> dict[str, object]:
    """The last restart ddflow saw for ``repo``: ``previous`` and ``boot_id`` (the two ids), when it
    was ``detected_at`` and the machine's ``boot_time``. ``{}`` when none was recorded or the file is
    corrupt, foreign or not a string pair: never a guess. The boot marker holds only the CURRENT id
    (the first look after a boot overwrites it), so this is where the previous one is kept."""
    try:
        with restart_marker(repo).open("rb") as fh:
            data = json.loads(fh.read(_RECORD_READ).decode("utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    if not all(isinstance(data.get(k), str) and data.get(k) for k in ("previous", "boot_id")):
        return {}
    return data


def _record_restart(repo: Path | str, prev: str, cur: str, now: float | None) -> None:
    """Keep the pair of ids and the time a changed boot was seen (best effort, like the marker)."""
    btime = boot_time()
    rec = {
        "previous": prev,
        "boot_id": cur,
        "detected_at": float(now) if now is not None else btime,
        "boot_time": btime,
    }
    try:
        fsio.atomic_write(restart_marker(repo), json.dumps(rec) + "\n")
    except OSError:
        pass


def _record(m: Path, cur: str) -> None:
    """Persist the current boot id (best-effort): a torn or unwritable marker is never a
    proof of anything, so a failed write is swallowed after leaving the old value intact."""
    try:
        m.parent.mkdir(parents=True, exist_ok=True)
        fsio.atomic_write(m, cur + "\n")
    except OSError:
        pass


def observe_boot(repo: Path | str, now: float | None = None) -> dict[str, object]:
    """Record the current boot id and say whether it CHANGED since ddflow last looked.

    Returns ``{"boot_id": cur, "previous": stored, "changed": bool}``. ``changed`` is True
    ONLY when the current id differs from a previous READABLE id -- a reboot proven. A
    missing marker is a baseline, not a reboot; an unreadable one is unknown. The write is
    best-effort: an unwritable marker cannot un-prove a change two readable values prove. On a
    change the previous and current ids are also kept in ``restart.json`` (``restart_record``),
    stamped ``now`` (the caller's clock) when given. In a repository with no ``.ddflow/`` (not
    adopted) nothing is written and ``changed`` is False.
    """
    cur = boot_id()
    if not cur:
        return {"boot_id": "", "previous": stored_boot(repo), "changed": False}
    if not (Path(repo) / ".ddflow").is_dir():
        # An unadopted repository gets nothing written: a read (`ddflow status`) must not create
        # `.ddflow/`, which would also make the "is this project adopted?" check answer yes.
        return {"boot_id": cur, "previous": "", "changed": False}
    m = boot_marker(repo)
    try:
        prev = m.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        # never seen this machine: a first sighting establishes the BASELINE, it is not a
        # reboot (there is no previous readable id to differ from).
        _record(m, cur)
        return {"boot_id": cur, "previous": "", "changed": False}
    except (OSError, UnicodeError):
        _record(m, cur)  # unreadable: unknown previous, never a reboot from it
        return {"boot_id": cur, "previous": "", "changed": False}
    if not prev:
        # absent OR empty: no previous READABLE id -> a baseline, not a reboot.
        _record(m, cur)
        return {"boot_id": cur, "previous": "", "changed": False}
    if prev == cur:
        return {"boot_id": cur, "previous": prev, "changed": False}
    # the pair of ids first: the marker write below destroys the previous id, and a failed second
    # write must leave the restart seen (a changed boot is proven by the two ids read here)
    _record_restart(repo, prev, cur, now)
    _record(m, cur)
    return {"boot_id": cur, "previous": prev, "changed": True}
