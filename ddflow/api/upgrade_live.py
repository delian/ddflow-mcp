"""Does an upgrade reach the MCP servers that run now without a restart (SU-upgrade-report)?

One judgement per running `ddflow-mcp` shim of the project, from the record each keeps under
`.ddflow/local/mcp-servers/` (`mcpshim.stale`) and the source on disk now:

* `current`: it runs the code on disk;
* `soft`: only its worker's source changed. The shim swaps the worker by itself, before one of the
  coming calls (it looks at most every `[mcp].shim_stale_check_every_s`, and puts a swap off while
  too many old workers still serve calls): no restart;
* `hard`: its agent must be restarted (or the MCP server reconnected), with the reason. The shim's
  own code changed, which a worker swap does not replace, and it may not restart itself
  ([mcp].shim_hard_restart), was not asked to, or could not; or the swap is off; or the shim is
  from a ddflow that did not record what it runs, so nothing says that it is soft;
* `unknown`: its record, or all of them, could not be read. Never shown as "none".

With the comparison the surfaces hand in (`ClientView`), a server that takes the new code by itself
is still `hard` when its client holds a tool list that the new code breaks and will not replace it;
the row then names the client and the rung of `surfaces.ifacedigest.classify` that decided. Where
the client's list is not known the row says that it was not compared.

What it cannot see: a shim that has not started a worker yet (it has no record), a server started
without the shim, and a changed prompt.
It starts and signals nothing. `ask` leaves the running shims a note, which one that may restart
itself reads (SU-upgrade-integration); everything else only reads.

Ports and adapters: no new one. The records, the source scan and the pid check are
`mcpshim.stale`'s, the one module that may do them by hand; this one (api layer, the only layer
above it that may import it) judges and words what they say.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from functools import cache, partial
from pathlib import Path
from typing import Any

from ..mcpshim import stale as ST
from ..mcpshim.limits import RESTART_AUTO, RESTART_OFF, RESTART_ON_UPGRADE

CURRENT, SOFT, HARD, UNKNOWN = "current", "soft", "hard", "unknown"
#: Pids named per line, and lines of reasons; the rest is a count.
SHOWN = 8
#: Characters of a reason a record gives: it is a file's text, not ours.
REASON_CHARS = 160

#: Characters of a client's name and version.
CLIENT_CHARS = 60
#: What a kept tool list means to its client now: -> {kind, rung, why} (`surfaces.ifacelive.view`).
ClientView = Callable[[dict[str, Any]], dict[str, Any]]

#: The rung on which a client gets new tools only after a restart (`ifacedigest.classify`).
PENDING = 3

_FIRST = (UNKNOWN, HARD, SOFT, CURRENT)
TODO = {
    CURRENT: "nothing to do",
    SOFT: "no restart needed",
    HARD: "restart the agent, or reconnect its MCP server",
    UNKNOWN: "restart the agent to be sure",
}


def _own(rec: dict[str, Any], asked: bool) -> tuple[str, str]:
    """The shim's own code changed: does it take the new one by itself?"""
    why = "the shim's own code changed, which a worker swap does not replace"
    if said := " ".join(str(rec.get("refused") or "").split())[:REASON_CHARS]:
        return HARD, f"{why}; it could not restart itself: {said}"
    may = rec.get("restart", RESTART_OFF)
    if may == RESTART_AUTO or (may == RESTART_ON_UPGRADE and asked):
        return SOFT, "it restarts itself on the same connection, at one of its coming calls"
    if may == RESTART_ON_UPGRADE:
        return HARD, f"{why}; `ddflow upgrade --apply` asks it to restart itself"
    return HARD, why


def _judge(
    rec: dict[str, Any],
    stamps: Callable[[str], tuple[str, str]],
    asked: Callable[[str], bool],
) -> tuple[str, str]:
    worker, own = stamps(rec["src_root"])
    if "shim" not in rec:
        return HARD, "it was started by an older ddflow that did not record what it runs"
    if rec["shim"] != own:
        return _own(rec, asked(own))
    if rec["stamp"] == worker:
        return CURRENT, "it runs the code on disk"
    if rec.get("swap"):
        return SOFT, "it takes the new code by itself, at one of its coming calls"
    return HARD, "its worker swap is off ([mcp].on_upgrade = off)"


def _for_client(
    repo: Path, rec: dict[str, Any], kind: str, why: str, view: ClientView | None
) -> dict[str, Any]:
    """The judgement with what the code on disk means to the server's client. Only the list the
    client holds can make a server that takes the code by itself a hard one."""
    if kind not in (CURRENT, SOFT):
        return {"class": kind, "why": why}
    not_known = {"class": kind, "why": f"{why}; the tools its client holds were not compared"}
    if view is None or Path(rec["src_root"]) != Path(ST.package_root()):
        return not_known  # it runs another copy of ddflow: this one's tools say nothing of it
    if (held := ST.held(repo, rec)) is None:
        return not_known
    try:
        got = view(held)
    except (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError):
        return not_known
    row = {"client": _client(held["client"]), "rung": got["rung"]}
    if got["rung"] == 1:
        return {"class": kind, "why": why, **row}
    if got["kind"] == HARD:
        return {"class": HARD, "why": got["why"], **row}
    return {"class": SOFT, "why": f"{why}; {got['why']}", **row}


def _client(info: dict[str, str]) -> str:
    """The client's own words for itself, cut and printable."""
    said = " ".join(f"{info.get('name', '')} {info.get('version', '')}".split())
    return "".join(c for c in said if c.isprintable())[:CLIENT_CHARS]


#: What the surfaces registered (`provide_client_view`): how to compare tool lists for a project.
_FACTORY: list[Callable[[Path], ClientView]] = []


def provide_client_view(factory: Callable[[Path], ClientView]) -> None:
    """Hand in the comparison of tool lists, which only the surfaces can make. The command line and
    the MCP tools do so where they load the api; without it servers are judged by their code alone."""
    _FACTORY[:] = [factory]


def _look(repo: Path) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """record -> its row, for one look at the servers of ``repo``: the source each runs from and the
    comparison are read once, however many there are."""
    view = None
    with suppress(OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError):
        view = _FACTORY[0](repo) if _FACTORY else None  # without it: judged by their code alone

    @cache
    def stamps(root: str) -> tuple[str, str]:
        return ST.stamp(ST.scan(root)), ST.stamp(ST.own_scan(root))

    def row(rec: dict[str, Any]) -> dict[str, Any]:
        try:
            kind, why = _judge(rec, stamps, partial(ST.asked, repo))
        except (OSError, ValueError) as exc:  # this one's source; the others are still judged
            kind, why = UNKNOWN, f"its source could not be read ({type(exc).__name__})"
        return {"pid": rec["pid"], **_for_client(repo, rec, kind, why, view)}

    return row


def servers(repo: Path) -> list[dict[str, Any]]:
    """`{pid, class, why}` of each running shim of the project, with `client` and `rung` where the
    tools its client holds could be compared. Never raises. The ONE judgement: `ddflow upgrade`,
    `ddflow doctor`, the session start and the tool results all word its rows."""
    try:
        found, unread, cut = ST.survey(repo)
    except OSError as exc:
        why = f"the records of the running MCP servers could not be read ({type(exc).__name__})"
        return [{"pid": 0, "class": UNKNOWN, "why": why}]
    row = _look(repo)
    out = [row(rec) for rec in found]
    out += [{"pid": p, "class": UNKNOWN, "why": "its record could not be read"} for p in unread]
    if cut:
        why = f"{cut} more running server(s) were not looked at (at most {ST.MAX_RECORDS} are)"
        out.append({"pid": 0, "class": UNKNOWN, "why": why})
    return out


def server_of(repo: Path, connection: str) -> dict[str, Any] | None:
    """The row of the server that serves ``connection``; None when there is no record of it."""
    if not connection:
        return None
    mine = [rec for rec in ST.records(repo) if rec.get("connection") == connection]
    return _look(repo)(mine[0]) if mine else None


def ask(repo: Path) -> None:
    """After an upgrade: ask the running shims to restart on the shim code that is on disk now.
    Only one with [mcp].shim_hard_restart = on_upgrade that runs older code heeds it, at one of
    its coming calls. A courtesy: when it cannot be written, `servers` still calls them hard."""
    stamps = set()
    try:
        for root in {rec["src_root"] for rec in ST.survey(repo)[0]}:
            with suppress(OSError, ValueError):  # a damaged record: `servers` says so
                stamps.add(ST.stamp(ST.own_scan(root)))
        if stamps:
            ST.ask(repo, stamps)
    except OSError:
        pass


def _headline(rows: list[dict[str, Any]]) -> str:
    """How many servers run, by class. A row without a pid stands for an unknown number."""
    known = [r for r in rows if r["pid"]]
    if not known:
        return "running MCP servers of this project: how many is unknown"
    count = {k: sum(r["class"] == k for r in known) for k in TODO}
    total = ", ".join(f"{n} {k}" for k, n in count.items() if n)
    least = "at least " if len(known) < len(rows) else ""
    return f"running MCP servers of this project: {least}{len(known)} ({total})"


def _line(kind: str, why: str, pids: list[int]) -> str:
    named = ", ".join(str(p) for p in pids[:SHOWN] if p)
    more = f", +{len(pids) - SHOWN} more" if len(pids) > SHOWN else ""
    return f"  [{kind}] {why}: {TODO[kind]}" + (f" (pid {named}{more})" if named else "")


def start_line(rows: list[dict[str, Any]]) -> str:
    """One line for a session's start, "" when no agent has to be restarted and every server was
    judged. A row without a pid stands for servers that nobody looked at."""
    known = [r for r in rows if r["pid"]]
    said = [f"{r['why']}: {TODO[UNKNOWN]}" for r in rows if not r["pid"]][:1]
    if bad := sum(r["class"] in (HARD, UNKNOWN) for r in known):
        said.insert(
            0,
            f"{bad} of {len(known)} running MCP server(s) of this project need their agent "
            "restarted, or could not be judged: `ddflow upgrade --status` says which and why",
        )
    return "; ".join(said)


def own_line(row: dict[str, Any]) -> str:
    """For the client of the server ``row`` is of: what is asked of it, "" when nothing is."""
    if row["class"] == HARD:
        return f"this connection's ddflow MCP server is out of date: {row['why']}: {TODO[HARD]}"
    if row.get("rung") == PENDING:
        return f"this connection's ddflow MCP server was upgraded: {row['why']}"
    return ""


def render(rows: list[dict[str, Any]], *, quiet: bool = False) -> list[str]:
    """The servers as text lines, one per class and reason, what needs a person first; none when
    there is no server. ``quiet``: none either when all are current, and no line for those."""
    if not rows or (quiet and all(r["class"] == CURRENT for r in rows)):
        return []
    groups: dict[tuple[str, str], list[int]] = {}
    rows = [{**r, "why": f"{r['client']}: {r['why']}"} if r.get("client") else r for r in rows]
    for r in sorted(rows, key=lambda r: _FIRST.index(r["class"])):
        groups.setdefault((r["class"], r["why"]), []).append(r["pid"])
    lines = [_headline(rows)]
    lines += [_line(kind, why, pids) for (kind, why), pids in list(groups.items())[:SHOWN]]
    if quiet:
        lines = [ln for ln in lines if not ln.startswith(f"  [{CURRENT}]")]
    if len(groups) > SHOWN:
        lines.append(f"  +{len(groups) - SHOWN} more reason(s): `ddflow --json upgrade --status`")
    return lines
