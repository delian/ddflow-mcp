"""`ddflow procs`: the ledger of processes ddflow started, its orphans, and the reaper.

Reading is free. `reap` stops only ledgered orphans (identity re-checked at the signal, owner
gone), at most `[procs].max_per_pass` per call, unless `[procs].reap` is off. A process of
unknown origin is listed (`lookalikes`), never stopped (PROC-ledger-reaper)."""

from __future__ import annotations

from pathlib import Path

from ..adapters import clock as CLK
from ..adapters import contain as CT
from ..adapters import proccontrol as PC
from ..adapters import procscan as PS
from ..core import outcome as O
from ..services.procs import ledger as L
from ..services.procs import model as M
from ..services.procs import reaper as R
from ._base import _load

KIND = "procs"


def _policy(cfg) -> R.Policy:
    p = cfg.procs
    return R.Policy(
        grace_s=float(p.grace_s), max_per_pass=p.max_per_pass, max_age_s=float(p.max_age_s)
    )


def _row(a: R.Assessment) -> str:
    e = a.entry
    cmd = " ".join(e.argv)[:80]
    return f"  {e.id}  pid {e.pid}  {e.lifetime:<13} {e.kind:<9} {a.verdict:<8} {cmd}  ({a.reason})"


def _lookalike_row(p: PS.ProcInfo) -> str:
    return (
        f"  pid {p.pid}  {' '.join(p.argv)[:80]}  cwd {p.cwd or '?'}\n"
        f"    not recorded by ddflow, never stopped by it. To stop it yourself: "
        f"inspect it, then end that one pid by hand"
    )


def _record(log, table, pid, fields) -> O.Outcome:
    try:
        e = L.register(log, table, pid, **fields)
    except L.LedgerError as exc:
        return O.failed(KIND, str(exc))
    return O.ok(
        KIND,
        recorded={"id": e.id, "pid": e.pid, "lifetime": e.lifetime, "kind": e.kind},
        text=f"recorded {e.id}: pid {e.pid} ({e.kind}, {e.lifetime}, owner {e.owner or e.owner_pid})",
    )


def _listing(found, open_count, orphans_only) -> tuple[dict, list[str]]:
    shown = [a for a in found if a.verdict == R.ORPHAN] if orphans_only else found
    data: dict = {
        "open": open_count,
        "entries": [
            {"id": a.entry.id, "pid": a.entry.pid, "verdict": a.verdict, "reason": a.reason,
             "kind": a.entry.kind, "lifetime": a.entry.lifetime, "owner": a.entry.owner}
            for a in shown
        ],
    }  # fmt: skip
    return data, [f"{open_count} process(es) in the ledger; {len(shown)} shown", *map(_row, shown)]


def _lookalikes(cfg, entries, data, lines) -> None:
    got = R.lookalikes(PS.DEFAULT.snapshot(), entries.values(), cfg.procs.lookalike)
    data["lookalikes"] = [{"pid": p.pid, "argv": list(p.argv), "cwd": p.cwd} for p in got]
    lines += [f"{len(got)} unrecorded lookalike(s) (listed only):", *map(_lookalike_row, got)]


def _reaping(log, cfg, table, clock, open_, data, lines) -> O.Outcome | None:
    """Run the reap; an outcome when it refuses or has nothing to do, None to carry on."""
    if cfg.procs.reap == "off":
        return O.refused(
            KIND,
            "[procs].reap is off: ddflow stops nothing. Allow it: "
            "`ddflow config procs.reap request` (MCP: ddflow_configure key=procs.reap value=request)",
            **data,
            text="\n".join(lines),
        )
    outs = R.reap(log, table, clock, _policy(cfg), open_, now=clock.wall())
    data["reaped"] = [
        {"id": o.entry.id, "pid": o.entry.pid, "result": o.result, "reason": o.reason} for o in outs
    ]
    lines += [f"{len(outs)} handled:"] + [
        f"  {o.entry.id}  pid {o.entry.pid}  {o.result}  ({o.reason})" for o in outs
    ]
    if not outs:
        return O.nothing(KIND, "no orphan to reap", **data, text="\n".join(lines))
    return None


def _tiers(cfg, host, data, lines) -> None:
    """What the host offers and what each lifetime would get under `[procs].containment_floor`."""
    facts = host.facts()
    floor = cfg.procs.containment_floor
    rows = {}
    for life in CT.Lifetime:
        d = CT.decide(facts, life, floor)
        rows[life.value] = {"tier": int(d.tier), "teardown": d.teardown, "refused": d.refused}
    data["tiers"] = {"floor": floor, "best": int(facts.best()), "lifetimes": rows,
                     "host": {k: getattr(facts, k) for k in facts.__dataclass_fields__}}  # fmt: skip
    lines += [
        f"containment floor {floor}; this host offers tier {int(facts.best())} ({facts.best().name.lower()})"
    ]
    lines += [
        f"  {name:<13} -> tier {r['tier']}{'  REFUSED: ' + r['refused'] if r['refused'] else ''}"
        for name, r in rows.items()
    ]


def procs(  # noqa: PLR0913 -- one keyword per field of the record/command
    repo: Path,
    *,
    orphans: bool = False,
    reap: bool = False,
    lookalikes: bool = False,
    record: int = 0,
    kind: str = "",
    lifetime: str = M.EPHEMERAL,
    owner: str = "",
    owner_pid: int = 0,
    agent: str = "",
    table: PC.ProcControl | None = None,
    clock: CLK.Clock | None = None,
    host: CT.Containment | None = None,
) -> O.Outcome:
    """Record a process (``record``), or show the ledger's open entries (``orphans``: only the
    orphans), the unrecorded lookalikes (``lookalikes``), or ``reap`` the orphans. ``table`` and
    ``clock`` default to the host."""
    log, cfg, _ = _load(repo, agent)
    table, clock = table or PC.DEFAULT, clock or CLK.DEFAULT
    if record:
        fields = {
            "kind": kind,
            "lifetime": lifetime,
            "owner": owner or agent,
            "owner_pid": owner_pid,
        }
        return _record(log, table, record, fields)
    entries = L.entries(log.read_all())
    open_ = [e for e in entries.values() if e.state == M.RUNNING]
    found = R.report(open_, table, _policy(cfg), now=clock.wall())
    data, lines = _listing(found, len(open_), orphans or reap)
    if lookalikes:
        _lookalikes(cfg, entries, data, lines)
    _tiers(cfg, host or CT.DEFAULT, data, lines)
    if reap:
        stop = _reaping(log, cfg, table, clock, open_, data, lines)
        if stop is not None:
            return stop
    return O.ok(KIND, **data, text="\n".join(lines))
