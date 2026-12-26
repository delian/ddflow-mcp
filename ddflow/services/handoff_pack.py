"""The handoff pack: what a fresh lead session needs to carry on after a restart (DX-handoff-pack).

DERIVED, never hand-written, and a pure function of its inputs: the event log, the folded
state, the config and a clock reading. It joins what ddflow already keeps (the lane ledger,
the fleet registry and its resume answers, the coordinator screen's queue and pending asks,
the merged schedules, the operator's prompts and agents' notes, preference memories) and
adds nothing but the recorded directives (`session.note` with source ``directive``) and a
non-secret machine profile. It starts nothing: the RESUME section names the command that
resumes each stopped lane, and running it is the lead's act (a lane launches only from an
approved template).

Everything an agent or the operator wrote is free text: it is redacted, cut at
``[handoff_pack] note_chars`` and fenced as recorded data (`core.provenance.fence`), and the wire
form carries only the fenced text, never a raw copy. Each section is cut at
``[handoff_pack] max_rows`` and says how many rows it left out. The worktree-level pack (uncommitted
files, local-layer overrides: WD-pack) is a separate task and is not built here.
"""

from __future__ import annotations

import copy
import platform
import re
import shlex
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from ..adapters.proc import cpu_count
from ..config import Config
from ..config_sections.handoff_pack import PACK_SECTIONS
from ..core import provenance as PV
from ..core import version as V
from ..core.clock import fmt_age
from ..core.events import Event
from ..core.records import State
from . import coordinator_view as CV
from . import fleet as FL
from . import handoff_order as HO
from . import lane_directive as LD
from . import lanes as LN
from . import workdir as WD
from .gates import running
from .sessions import redact

SECTIONS = PACK_SECTIONS
DIRECTIVE = LD.DIRECTIVE
TARGET = LD.TARGET
directive_text = LD.target_text


def record_directive(
    log: Any, cfg: Config, session_id: str, to: str, text: str, *, item: str = ""
) -> None:
    """Write one lead-to-lane message into the log as a directive note, redacted like any note."""
    clean, _ = redact(directive_text(to, text), cfg)
    log.append("session.note", session_id, {"text": clean, "item": item, "source": DIRECTIVE})


def _text(cfg: Config, raw: str) -> str:
    """``raw`` redacted again, cut, and made inert for the reader: bare text, no fence yet."""
    cap = int(cfg.handoff_pack.note_chars)
    if cap <= 0 or not raw:
        return ""
    clean, _n = redact(raw, cfg)  # fails closed: a placeholder, never the raw text
    return clean[:cap]


def _fence(cfg: Config, kind: str, ident: str, raw: str, by: str, source: str = "") -> str:
    """Recorded by an agent, so trust ``agent`` always; ``source`` says whose words it quotes.
    An operator prompt is an agent's record of it (a hook or relay wrote the event), so it is not
    promoted to operator trust: nothing in the log proves who typed it."""
    return PV.fence(kind, ident, _text(cfg, raw), PV.Origin(PV.AGENT, by, source))


def _cut(rows: Sequence[Any], cap: int, partial: dict[str, int], name: str) -> list[Any]:
    if cap > 0 and len(rows) > cap:
        partial[name] = len(rows) - cap
        return list(rows[:cap])
    return list(rows)


def _newest(events: Iterable[Event], kinds: tuple[str, ...]) -> list[Event]:
    return sorted((e for e in events if e.kind in kinds), key=lambda e: (e.ts, e.id), reverse=True)


def _directives(events: Sequence[Event], cfg: Config) -> list[dict[str, Any]]:
    rows = []
    for e in _newest(events, ("session.note", "session.prompt")):
        text = str(e.data.get("text") or "")
        if e.kind == "session.prompt":
            target, by, kind = "", "operator", "operator-prompt"
        elif e.data.get("source") == DIRECTIVE:
            m = TARGET.match(text)
            target = PV.clean(m.group(1)) if m else ""
            text = text[m.end() :] if m else text
            by, kind = PV.clean(e.agent), "directive"
        else:
            continue
        rows.append(
            {
                "at": e.ts,
                "by": by,
                "target": target,
                "item": PV.clean(str(e.data.get("item") or "")),
                "fenced": _fence(
                    cfg, kind, e.id[:12], text, by, "operator" if by == "operator" else ""
                ),
            }
        )
    return rows


def _reports(events: Sequence[Event], cfg: Config) -> list[dict[str, Any]]:
    rows = []
    for e in _newest(events, ("session.note", "session.ended")):
        if e.kind == "session.note" and e.data.get("source") == DIRECTIVE:
            continue
        text = str(e.data.get("text" if e.kind == "session.note" else "summary") or "")
        if not text.strip():
            continue
        by = PV.clean(e.agent)
        rows.append(
            {
                "at": e.ts,
                "by": by,
                "kind": "note" if e.kind == "session.note" else "session-summary",
                "item": PV.clean(str(e.data.get("item") or "")),
                "fenced": _fence(cfg, "report", e.id[:12], text, by),
            }
        )
    return rows


def _preferences(st: State, cfg: Config) -> list[dict[str, Any]]:
    tag = cfg.handoff_pack.preference_tag
    if not tag:
        return []
    live = [m for m in st.memories.values() if m.live and tag in m.tags]
    live.sort(key=lambda m: (m.at, m.id), reverse=True)
    return [
        {
            "id": PV.clean(m.id),
            "fenced": PV.fence("memory", m.id, _text(cfg, m.text), PV.memory_origin(m)),
        }
        for m in live
    ]


def _machine() -> dict[str, Any]:
    """Non-secret facts a restart loses: no host name, no path, no address, no key. Nothing live
    (no load reading, no clock), so the pack is the same from every surface."""
    return {
        "ddflow": V.running(),
        "python": platform.python_version(),
        "system": f"{platform.system()} {platform.machine()}".strip(),
        "cpus": cpu_count(),
    }


_KEY = re.compile(r"[a-z_]{1,32}")


def _kind_of(source: object) -> str:
    word = str(source or "").split(":", 1)[0]
    return word if word in ("log", "cadence", "file") else ""


def _schedules(defs: Sequence[dict[str, Any]], cfg: Config) -> list[dict[str, Any]]:
    return [
        {
            "id": PV.clean(str(d.get("id", ""))),
            "fenced": _fence(cfg, "schedule", str(d.get("id", "")), str(d.get("title", "")), ""),
            "enabled": bool(d.get("enabled", True)),
            "source": _kind_of(d.get("source", "")),  # "log", "cadence" or "file": never a path
            "cadence": {  # numbers only: a string here would be free text outside the fence
                k: v
                for k, v in dict(d.get("cadence") or {}).items()
                if isinstance(v, (int, float))
                and not isinstance(v, bool)
                and _KEY.fullmatch(str(k))
            },
        }
        for d in defs
    ]


_NO_DIRECTIVE = {
    "directive": "",
    "agent_id": "",
    "brief": "",
    "directive_at": "",
    "cut": False,
    "directive_source": "",
    "directive_unavailable": "",
}


def _directive_of(
    cfg: Config, d: dict[str, Any] | None, item: str, lane: str, reader: Any
) -> dict[str, Any]:
    """The launch directive of ``lane`` for its unfinished ``item``, fenced as data: the recorded
    one (`ddflow lanes directive`), else what the harness transcript says (RS-transcript-directive-
    reader, marked unverified), else why neither is available. A recorded one for another item is
    not offered."""
    if d and d["item"] and item and d["item"] != item:  # recorded for other work: not offered
        why = f"a directive is recorded for item {d['item']}, not {item}"
        return {**_NO_DIRECTIVE, "directive_unavailable": PV.clean(why)}
    if d:
        fenced = PV.fence(
            "directive", d["id"][:12], d["text"], PV.Origin(PV.AGENT, d["by"], ""), inline=False
        )
        return {
            **_NO_DIRECTIVE,
            "directive": fenced,
            "agent_id": d["agent_id"],
            "brief": d["brief"],
            "directive_at": d["at"],
            "cut": d["cut"],
            "directive_source": "log",
        }
    if reader is None:
        return dict(_NO_DIRECTIVE)
    got = reader(lane)
    if not got.ok:
        return {**_NO_DIRECTIVE, "directive_unavailable": PV.clean(got.reason)}
    fenced = PV.fence(
        "transcript", got.agent_id, got.text, PV.Origin(PV.AGENT, "harness-transcript", ""),
        inline=False,
    )  # fmt: skip
    return {
        **_NO_DIRECTIVE,
        "directive": fenced,
        "agent_id": PV.clean(got.agent_id),
        "directive_at": PV.clean(got.at),
        "cut": got.cut,
        "directive_source": "transcript",
    }


def _resume(
    entries: Sequence[FL.Entry],
    st: State,
    now: float,
    grace_s: float,
    *,
    cfg: Config | None = None,
    directives: dict[str, dict[str, Any]] | None = None,
    transcript_reader: Any = None,
    enrich: int = 0,
    order: Sequence[FL.Entry] | None = None,
) -> list[dict[str, Any]]:
    """One row per unfinished item a stopped agent left, in ``order`` (the handoff order: dead with
    a live lease, then the most recently heard from; default: the registry's). Each row is the
    registry's own resume answer (pure, idempotent): a taken-over or finished item has none.
    A lane whose launch directive was recorded (`ddflow lanes directive`) carries it whole, with
    the branch, the lease time left and the command that resumes it under the SAME identity."""
    rows, seen = [], set()
    cfg = cfg or Config()
    directives = directives or {}
    for e in order if order is not None else entries:
        res = FL.resume(entries, e.name, st, now, grace_s)
        live_lease = False
        if not res["eligible"] and HO.dead_with_live_lease(e, cfg, now):
            # it stopped but its lease still runs: the same identity resumes it at once
            it0 = st.items.get(e.item)
            if it0 is not None and not it0.terminal:
                res = {
                    **res,
                    "eligible": True,
                    "item": e.item,
                    "worktree": e.worktree,
                    "command": f"ddflow lanes brief {LN.safe(e.name)}",
                }
                live_lease = True
        if not res["eligible"] or res["item"] in seen:
            continue
        seen.add(res["item"])
        it = st.items.get(res["item"])
        rows.append(
            {
                "lane": LN.safe(e.name),
                "class": e.cls,
                "item": LN.safe(res["item"]),
                "worktree": LN.safe(res.get("worktree", "")),
                "branch": LN.safe(it.lease.branch) if it and it.lease else "",
                "lease_s": e.lease_s,
                "lease_live": live_lease,
                "stop_reason": e.stop_reason,
                "command": f"DDFLOW_AGENT={shlex.quote(LN.safe(e.name))} {res['command']}",
                **(
                    _directive_of(
                        cfg,
                        directives.get(PV.clean(e.name)),
                        res["item"],
                        e.name,
                        transcript_reader,
                    )
                    if enrich <= 0 or len(rows) < enrich  # only the rows the pack will show
                    else dict(_NO_DIRECTIVE)
                ),
            }
        )
    return rows


def _hidden_resumes(
    entries: Sequence[FL.Entry], ghosts: set[str], st: State, now: float, grace_s: float
) -> dict[str, int]:
    """The resumable items of the ghosts left out of RESUME, counted by class."""
    out: dict[str, int] = {}
    for e in entries:
        if e.name in ghosts and FL.resume(entries, e.name, st, now, grace_s)["eligible"]:
            out[e.cls] = out.get(e.cls, 0) + 1
    return out


def _risks(
    entries: Sequence[FL.Entry],
    cv: dict[str, Any],
    resume: Sequence[dict[str, Any]],
    shown: set[str],
    tmp_only: Sequence[str] = (),
) -> list[str]:
    out = list(tmp_only)
    failed = sum(1 for r in resume if r["class"] == FL.FAILED)
    if resume:
        out.append(
            f"{len(resume)} item(s) left unfinished by a stopped agent"
            + (f", {failed} stopped on a failure" if failed else "")
            + (": see RESUME" if "resume" in shown else "")
        )
    if cv["approvals"]:
        out.append(
            f"{len(cv['approvals'])} ask(s) pending for a person"
            + (": see ASKS" if "asks" in shown else "")
        )
    idle = [h for h in cv["holders"] if h["idle"]]
    if idle:
        out.append(f"{len(idle)} lease holder(s) quiet past lanes.idle_s")
    if not entries:
        out.append("no agent has been seen: the fleet starts from nothing")
    return out


def build(
    events: Sequence[Event],
    st: State,
    cfg: Config,
    now: float,
    plan: Any,
    *,
    schedules: Sequence[dict[str, Any]] = (),
    suites: Sequence[dict[str, Any]] = (),
    transcript_reader: Any = None,
    repo: Path | None = None,
) -> dict[str, Any]:
    """The pack as a dict: only the sections ``[handoff_pack] sections`` names, each cut at
    ``max_rows``, free text fenced. ``partial`` names the rows each section left out."""
    cap = int(cfg.handoff_pack.max_rows)
    want = set(cfg.handoff_pack.sections)
    partial: dict[str, int] = {}
    wide = copy.copy(cfg)
    wide.lanes = copy.copy(cfg.lanes)
    wide.lanes.coordinator_max_rows = 0  # this module cuts, once
    probe = running.running_since(repo) if repo is not None else None
    ledger = LN.build(events, st, wide, now, plan, probe=probe)
    known = FL.ledger(events, st, wide, now, plan, probe=probe)
    entries = FL.registry(events, known, st, wide, now)
    cv = CV.build(ledger, st, wide, now, plan, suites=suites)
    directives = LD.latest(events, cfg)
    shown, ghost_counts, ghosts = HO.arrange(entries, cfg, now)
    resume = _resume(
        entries,
        st,
        now,
        cfg.lease.grace_s,
        cfg=cfg,
        directives=directives,
        transcript_reader=transcript_reader,
        enrich=cap,
        order=shown,
    )
    pack: dict[str, Any] = {"partial": partial}
    if "queue" in want:
        pack["queue"] = {
            "ready": dict(_cut(list(cv["ready"].items()), cap, partial, "queue.ready")),
            "holders": _cut(cv["holders"], cap, partial, "queue.holders"),
            "free": _cut(cv["free"], cap, partial, "queue.free"),
            "suites": _cut(cv["suites"], cap, partial, "queue.suites"),
        }
    if "fleet" in want:
        pack["fleet"] = [e.as_dict(now) for e in _cut(shown, cap, partial, "fleet")]
        pack["fleet_total"] = len(entries)
        pack["fleet_hidden"] = ghost_counts
    if "resume" in want:
        pack["resume"] = _cut(resume, cap, partial, "resume")
        pack["resume_hidden"] = _hidden_resumes(entries, ghosts, st, now, cfg.lease.grace_s)
    if "asks" in want:
        pack["asks"] = _cut(cv["approvals"], cap, partial, "asks")
    if "schedules" in want:
        pack["schedules"] = _cut(_schedules(schedules, cfg), cap, partial, "schedules")
    if "directives" in want:
        pack["directives"] = _cut(_directives(events, cfg), cap, partial, "directives")
    if "reports" in want:
        pack["reports"] = _cut(_reports(events, cfg), cap, partial, "reports")
    if "preferences" in want:
        pack["preferences"] = _cut(_preferences(st, cfg), cap, partial, "preferences")
    if "machine" in want:
        pack["machine"] = _machine()
    if "risks" in want:
        tmp_only = WD.tmp_notes(
            cfg,
            [
                (h["lane"], directives.get(PV.clean(h["lane"]), {}).get("brief", ""))
                for h in cv["holders"]
            ],
            repo,
        )
        pack["risks"] = _risks(entries, cv, resume, want, tmp_only)
    return pack


def _more(pack: dict[str, Any], name: str, label: str) -> list[str]:
    n = pack.get("partial", {}).get(name)
    return [f"  ({n} more {label} not shown; [handoff_pack] max_rows)"] if n else []


def _sec_queue(pack: dict[str, Any], now: float) -> list[str]:
    q = pack["queue"]
    out = [f"  ready {ph}: {n}" for ph, n in q["ready"].items()] or ["  nothing ready"]
    out += _more(pack, "queue.ready", "ready phases")
    out += [
        f"  holds {LN.safe(h['lane'])} {LN.safe(h['item'])} {h['state']}"
        + (" (quiet)" if h["idle"] else "")
        for h in q["holders"]
    ]
    out += _more(pack, "queue.holders", "holders")
    if q["free"]:
        out.append("  free: " + ", ".join(LN.safe(n) for n in q["free"]))
    out += _more(pack, "queue.free", "free lanes")
    out += [
        f"  suite pid {x.get('pid', '?')} {LN.safe(str(x.get('holder', '?')))}" for x in q["suites"]
    ]
    return out + _more(pack, "queue.suites", "suites")


def _by_class(counts: dict[str, int]) -> str:
    return ", ".join(
        f"{n} {cls}" for cls, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    )


def _sec_fleet(pack: dict[str, Any], now: float) -> list[str]:
    out = [_fleet_lines(pack, now), *_more(pack, "fleet", "agents")]
    hidden = pack.get("fleet_hidden") or {}
    if hidden:
        out.append(
            f"  ({sum(hidden.values())} ghost agent(s) hidden: {_by_class(hidden)}; silent past "
            "lanes.ghost_after_s with no live lease: `ddflow lanes fleet` lists them)"
        )
    return out


def _resume_lines(r: dict[str, Any]) -> list[str]:
    head = f"  {r['lane']} [{r['class']}] {r['item']}: {r['command']}" + (
        f"  (stopped: {r['stop_reason']})" if r["stop_reason"] else ""
    )
    if r.get("lease_live"):
        head += f"  (lease still held, {max(1, int(r['lease_s']) // 60)}m left)"
    if not r.get("directive"):
        why = r.get("directive_unavailable")
        return (
            [head, f"    no directive recorded; harness transcript unavailable: {why}"]
            if why
            else [head]
        )
    where = ", ".join(
        x
        for x in (
            f"worktree {r['worktree']}" if r["worktree"] else "",
            f"branch {r['branch']}" if r.get("branch") else "",
            f"lease {r['lease_s'] // 60}m left" if r.get("lease_s") else "lease not held",
            f"agent id {r['agent_id']}" if r.get("agent_id") else "",
            f"brief {r['brief']}" if r.get("brief") else "",
        )
        if x
    )
    src = (
        "from the harness transcript, unverified"
        if r.get("directive_source") == "transcript"
        else "recorded"
    )
    return [head, f"    {where}", f"    {src} {r['directive_at']}: {r['directive']}"]


def _sec_resume(pack: dict[str, Any], now: float) -> list[str]:
    out = [line for r in pack["resume"] for line in _resume_lines(r)] or ["  nothing to resume"]
    out += _more(pack, "resume", "resumes")
    hidden = pack.get("resume_hidden") or {}
    if hidden:
        out.append(
            f"  ({sum(hidden.values())} older stopped lane(s) with unfinished items hidden: "
            f"{_by_class(hidden)}; silent past lanes.ghost_after_s: `ddflow recover` lists them)"
        )
    return out


def _sec_asks(pack: dict[str, Any], now: float) -> list[str]:
    out = [
        f"  {a['id']} {fmt_age(a['age_s'], 'm')} {LN.safe(a['by'])}: {a['command']} -> {a['form']}"
        for a in pack["asks"]
    ] or ["  none pending"]
    return out + _more(pack, "asks", "asks")


def _sec_schedules(pack: dict[str, Any], now: float) -> list[str]:
    out = [
        f"  {s['id']} {'on' if s['enabled'] else 'off'} {s['cadence']} {s['fenced']}"
        for s in pack["schedules"]
    ] or ["  none"]
    return out + _more(pack, "schedules", "schedules")


def _rows_of(name: str):
    def section(pack: dict[str, Any], now: float) -> list[str]:
        out = []
        for row in pack[name]:
            who = f"{row['by']} " if row.get("by") else ""
            to = f"-> {row['target']} " if row.get("target") else ""
            out.append(f"  {row.get('at', '')} {who}{to}{row['fenced']}")
        return (out or ["  none"]) + _more(pack, name, name)

    return section


def _sec_machine(pack: dict[str, Any], now: float) -> list[str]:
    return ["  " + ", ".join(f"{k} {v}" for k, v in pack["machine"].items())]


def _sec_risks(pack: dict[str, Any], now: float) -> list[str]:
    return [f"  {r}" for r in pack["risks"]] or ["  none seen"]


_RENDER = {
    "queue": _sec_queue,
    "fleet": _sec_fleet,
    "resume": _sec_resume,
    "asks": _sec_asks,
    "schedules": _sec_schedules,
    "directives": _rows_of("directives"),
    "reports": _rows_of("reports"),
    "preferences": _rows_of("preferences"),
    "machine": _sec_machine,
    "risks": _sec_risks,
}


def render(pack: dict[str, Any], now: float = 0.0) -> str:
    """The pack as one screen of text; a cut section says how many rows it left out."""
    out: list[str] = [PV.DATA_RULE]
    for name in SECTIONS:
        if name in pack:
            out.append(name.upper())
            out += _RENDER[name](pack, now)
    return "\n".join(out)


def _fleet_lines(pack: dict[str, Any], now: float) -> str:
    rows = [
        FL.Entry(
            name=e["name"],
            cls=e["cls"],
            harness=e["harness"],
            model=e["model"],
            item=e["item"],
            heartbeat=e["heartbeat"],
            stop_reason=e["stop_reason"],
        )
        for e in pack["fleet"]
    ]
    return FL.render(rows, now)
