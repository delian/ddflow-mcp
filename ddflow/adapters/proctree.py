"""What a whole process tree waits on and talks to, read from procfs: the states of its processes
and the connections that leave it (`adapters.proc` walks the tree and reads one process). A lane
that hung at startup is judged and described with these (`services.lanes.startup`)."""

from __future__ import annotations

from pathlib import Path

from .proc import _process_stat_parts, descendants, process_stat


def tree_states(pid: int, *, limit: int, procfs: Path = Path("/proc")) -> list[str] | None:
    """One line per process of the tree rooted at ``pid`` (itself first, at most ``limit``): pid,
    parent, name, state and the kernel function it waits in (`wchan`). Never a command line."""
    found = descendants(pid, procfs)
    if found is None:
        return None
    out = []
    for p in [int(pid), *(c for c, _ in found)][:limit]:
        parts = _process_stat_parts(p, procfs)
        if parts is None or not parts[1][1:]:  # state and parent
            continue
        try:
            wchan = (
                (procfs / str(p) / "wchan").read_text(encoding="utf-8", errors="replace").strip()
            )
        except OSError:
            wchan = "unreadable"
        name, fields = parts
        out.append(f"pid {p} ppid {fields[1]} {name} state {fields[0]} wchan {wchan or '0'}")
    return out


#: /proc/net/tcp: the state code of an established connection, and how an IPv4 address is written
#: in the IPv6 table on a little- and a big-endian host (the two ends of one dual-stack connection
#: must compare equal).
_ESTABLISHED = "01"
_V4_IN_V6 = ("0000000000000000FFFF0000", "00000000000000000000FFFF")


def _plain(address: str) -> str:
    """``address:port`` with an IPv4-mapped IPv6 address written as the IPv4 one."""
    for prefix in _V4_IN_V6:
        address = address.removeprefix(prefix)
    return address


def _one_network(pids: list[int], procfs: Path) -> bool:
    """Every live process of ``pids`` is in the first one's network namespace: only its tables are
    read. One that cannot be told is not."""
    seen: set[str] = set()
    for p in pids:
        try:
            seen.add(str((procfs / str(p) / "ns" / "net").readlink()))
        except (FileNotFoundError, ProcessLookupError):
            continue  # gone
        except OSError:
            return False
    return len(seen) <= 1


def _socket_inodes(pid: int, procfs: Path) -> set[str] | None:
    """The socket inodes ``pid`` holds; empty for a process that is gone, None when unreadable."""
    out: set[str] = set()
    try:
        for fd in (procfs / str(pid) / "fd").iterdir():
            try:
                to = str(fd.readlink())
            except FileNotFoundError:
                continue  # closed while listed
            if to.startswith("socket:["):
                out.add(to[len("socket:[") : -1])
    except (FileNotFoundError, ProcessLookupError):
        return set()
    except OSError:
        return None
    return out


def tree_connections(pid: int, *, procfs: Path = Path("/proc")) -> list[int] | None:
    """The remote ports of the established TCP connections that LEAVE the process tree rooted at
    ``pid`` (a pair with both ends inside it is not one), sorted; None when that cannot be read
    (no procfs, another user's process, a process in another network namespace): unknown, never
    "none"."""
    found = descendants(pid, procfs) if pid > 0 else None
    if found is None or process_stat(pid, procfs) is None:
        return None
    tree = [int(pid), *(c for c, _ in found)]
    if not _one_network(tree, procfs):
        return None
    mine: set[str] = set()
    for p in tree:
        got = _socket_inodes(p, procfs)
        if got is None:
            return None
        mine |= got
    ends: list[tuple[str, str]] = []
    for table in ("tcp", "tcp6"):
        try:
            rows = (procfs / str(pid) / "net" / table).read_text(encoding="ascii").splitlines()[1:]
        except FileNotFoundError:
            if table == "tcp6":
                continue  # a host without IPv6
            return None
        except OSError:
            return None
        for row in rows:
            match row.split():  # sl, local, remote, state, ... inode in the tenth column
                case [_, local, remote, state, _, _, _, _, _, inode, *_] if (
                    state == _ESTABLISHED and inode in mine
                ):
                    ends.append((_plain(local), _plain(remote)))
    local = {a for a, _ in ends}
    return sorted(int(b.rsplit(":", 1)[1], 16) for _, b in ends if b not in local)
