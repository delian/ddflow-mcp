"""`ddflow harness list | show | doctor`: what each agent gets, and what is broken.

A read-only view over the descriptors (``services/harnessreg``) and what is on disk. It
answers three questions an operator otherwise answers by reading TOML and settings files:

* ``list``   -- every agent, whether this project was adopted for it, and its best rung;
* ``show``   -- for one agent, per canonical event the rung of the fallback ladder in
  effect, and per feature (commands, skills, subagents) what it supports;
* ``doctor`` -- drift between the descriptor and the repo: an unregistered MCP server, a
  missing hook with the command that installs it, a slash-command file that is gone.

The ladder (docs/ddflow/RESEARCH.md R-hx) is: native hook > declared, not delivering > wired, not injected > plugin > MCP first call > MCP instructions > instruction text. A fact the descriptor leaves out is NOT VERIFIED and is reported as ``nv``, never as an absence (see ``harnessreg``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..config import Config
from ..core import outcome as O
from ..mcpshim import clients, observe
from ..services import adopt as AD
from ..services import claudehooks as CH
from ..services import harness_suspend as HS
from ..services import harnessfacts as HF
from ..services import harnessreg as HR
from ..services import hookwriters as HW
from ..services import permissions as PERM
from ..services import planefacts as PF
from ..services.harness import mcp_launch_problem, mcp_registered
from ..services.harnessreg import Harness
from ..services.hookio import Plan, emit, fieldmap, native_door
from .harness_drv import harness_add, harness_lint, harness_probe, harness_test
from .setup.config import ConfigEdit, configure

NATIVE = "native hook"
DECLARED = "declared, not delivering"
WIRED = "wired, not injected"
PLUGIN = "plugin"
FIRST_CALL = "mcp first call"
MCP_TEXT = "mcp instructions"
TEXT = "instruction text"
NONE = "none"
NV = "nv"

#: Best first; `list` reports the best rung any event reaches. An event the descriptor
#: declares in `[hooks].inject` sits on `DECLARED` unless its handler CAN put something
#: through the door: session_start's brief always, pre_tool's refusal for the dialects
#: ddflow can actually deny in (hookio.native_door). An event WIRED but NOT declared in
#: `inject` never puts ddflow's output before the model either, so it reports `WIRED` --
#: except a wired pre_tool of a deny dialect, whose firing can still refuse the call in a
#: way the agent sees; and a wired session_start is judged by the same rule firstcall's
#: preamble is, falling back the ladder instead of claiming the view shows nothing.
LADDER = (NATIVE, DECLARED, WIRED, PLUGIN, FIRST_CALL, MCP_TEXT, TEXT, NONE)


def _hook_door_rung(h: Harness, event: str) -> str | None:
    """What a registered hook door reports for ``event``; ``None`` when the door decides
    nothing and the caller walks on (no hook, or the hook's events do not own ``event``)."""
    hk = h.hooks
    if hk is None or not (hk.style in HR.COMMAND_HOOK_STYLES and event in hk.events):
        return None
    can_deny = native_door(hk.deny or hk.emitter, h.facts)
    if event in hk.inject:
        if event == "session_start":
            # BOTH claims read ONE source -- this hk, never the registry: a copied harness
            # whose inject, events or emitter were changed must be judged by the copy. A
            # _silent dialect renders the neutral reply ("{empty}") and the door is
            # DECLARED.
            probe = Plan(
                h.id,
                fieldmap(hk.fields),
                hk.emitter,
                hk.inject,
                dict(hk.events),
                hk.deny,
                hk.shell_tools,
            )
            out = emit(probe, "session_start", "probe").strip()
            return NATIVE if out and out != "{}" else DECLARED
        if event == "pre_tool" and can_deny:
            return NATIVE
        return DECLARED  # the descriptor declares the door, the handler emits nothing
    if event == "pre_tool" and can_deny:
        return NATIVE  # wired; a refusal here is a reply the agent shows the model
    if event != "session_start":
        return WIRED  # a wired native door ddflow declares no injection at
    # A wired start the hook does not inject is delivered the fallback way instead
    # (firstcall.preamble rides the first call), exactly as hook_delivers reports it.
    return None


def event_level(h: Harness, event: str) -> str:
    """The rung of the fallback ladder that delivers ``event`` to this agent."""
    rung = _hook_door_rung(h, event)
    if rung is not None:
        return rung
    hk = h.hooks
    if h.plugin is not None and not h.plugin.none:
        return PLUGIN
    if hk is None and h.plugin is None:
        return NV
    if h.mcp.shape != "none":
        return FIRST_CALL if event == "session_start" else MCP_TEXT
    if h.instructions is not None and h.instructions.reads:
        return TEXT
    return NONE


def _feature(sec: Any) -> str:
    if sec is None:
        return NV
    return "no" if sec.none else f"yes ({sec.dir})" if sec.dir else "yes"


def levels(h: Harness) -> dict[str, str]:
    return {e: event_level(h, e) for e in HR.CANONICAL_EVENTS}


def best_level(h: Harness) -> str:
    got = [v for v in levels(h).values() if v in LADDER]
    return min(got, key=LADDER.index) if got else NV


def agent_table() -> list[tuple[str, str, str, str, str]]:
    """(title, id, MCP config path, hook style, best level) per descriptor, in rank order:
    the rows of the README's table of supported agents. A harness the shipped default
    suspends (`[harness].suspended`) says so in its title cell: the table is the same
    for every project, so it reads the default, not a project's override."""
    off = HS.default_suspended()
    return [
        (
            (h.title or h.id) + (" (suspended)" if h.id in off else ""),
            h.id,
            h.mcp.path or "none",
            h.hooks.style if h.hooks else "not verified",
            best_level(h),
        )
        for h in HR.load()
    ]


def _row(h: Harness, adopted: set[str], suspended: frozenset[str] = frozenset()) -> dict[str, Any]:
    return {
        "id": h.id,
        "family": h.family,
        "adopted": h.id in adopted,
        "suspended": h.id in suspended,
        "resume": HS.resume_hint(h.id) if h.id in suspended else "",
        "mcp": h.mcp.shape,
        "hooks": h.hooks.style if h.hooks else NV,
        "best": best_level(h),
    }


def harness_list(repo: Path) -> O.Outcome:
    adopted = set(AD.adopted_agents(repo))
    off = HS.suspended_ids(Config.load(repo))
    rows = [_row(h, adopted, off) for h in HR.load_in(repo)]
    lines = [
        f"{r['id']:<12} {'adopted' if r['adopted'] else '-':<8} mcp={r['mcp']:<12} "
        f"hooks={r['hooks']:<11} best={r['best']}"
        + (
            f"  SUSPENDED by [harness].suspended (nothing is installed or updated): "
            f"resume with `{r['resume']}`"
            if r["suspended"]
            else ""
        )
        for r in rows
    ]
    return O.ok("harness_list", harnesses=rows, message="\n".join(lines))


def _list_changed_line(harness_id: str) -> str:
    """Does this agent re-fetch its tool list on `notifications/tools/list_changed`? From the
    client table (`mcpshim/clients.py`), joined by descriptor id: what the table SAYS. What the
    shim acts on also depends on the version actually connected (a ranged row is trusted only from
    its `min_version`) and the row's age, so both are shown."""
    row = clients.by_harness(harness_id)
    if row is None:
        return f"{'list_changed':<13} no client row (unknown: treated as hard)"
    how = clients.basis(row)
    trust = {
        clients.RANGED: f"trusted from {row.min_version}",
        clients.EXPIRING: f"checked {row.checked}, expires unless verified",
    }.get(how, how)
    version = f" {row.verified_version}" if row.verified_version else ""
    return f"{'list_changed':<13} {row.list_changed} ({row.source}{version}, {row.key}; {trust})"


def _observed_line(repo: Path, harness_id: str, cfg: Config) -> str:
    """What the shims of this project saw this agent do, which counts before the table; "" when
    nothing was seen. Per version, as each is learned afresh."""
    rows = observe.read(
        repo, max_rows=cfg.mcp.observe_cache_rows, max_age_days=cfg.mcp.observe_cache_days
    )
    said = observe.line(harness_id, rows)
    return f"  {'observed':<13} {said}" if said else ""


def harness_show(repo: Path, which: str) -> O.Outcome:
    found = {h.id: h for h in HR.load_in(repo)}
    h = found.get(which)
    if h is None:
        return O.failed("harness_show", f"no harness {which!r}; known: {', '.join(found)}")
    lv = levels(h)
    feats = {
        "commands": _feature(h.commands),
        "skills": _feature(h.skills),
        "subagents": _feature(h.subagents),
    }
    lines = [f"{h.id} ({h.family}), adopted: {h.id in AD.adopted_agents(repo)}"]
    cfg = Config.load(repo)
    if h.id in HS.suspended_ids(cfg):
        lines.append("  " + HS.note(h.id))
    lines += [f"  {e:<13} {lv[e]}" for e in HR.CANONICAL_EVENTS]
    lines += [f"  {k:<13} {v}" for k, v in feats.items()]
    lines.append("  " + _list_changed_line(h.id))
    lines += filter(None, [_observed_line(repo, h.id, cfg)])
    if h.verified.unverified:
        lines.append("  not verified: " + ", ".join(h.verified.unverified))
    return O.ok("harness_show", id=h.id, levels=lv, features=feats, message="\n".join(lines))


def _hook_findings(repo: Path, h: Harness) -> list[dict[str, str]]:
    """Hook drift for ``h``, read from the hook WRITERS (`hookwriters`), the one place that knows
    which agents ddflow can write for: not the claude/gemini table (B-cursor-doctor-no-writer)."""
    if h.hooks is None or h.hooks.style not in HR.COMMAND_HOOK_STYLES:
        return []
    why = HW.unsupported(h)
    if why:
        return [_finding(h.id, "hooks", why, "")]
    try:
        rows = HW.state(repo, h)
    except (CH.SettingsError, HW.Unsupported) as exc:
        return [_finding(h.id, "hooks", f"{h.hooks.file} cannot be read: {exc}", "")]
    if others := HW.other_owners(repo, h):
        names = ", ".join(others)
        return [
            _finding(
                h.id,
                "hooks",
                f"{h.hooks.file} holds ddflow hooks for {names}, which share it",
                f"ddflow hooks uninstall --harness {names.split(', ')[0]}, then "
                f"ddflow hooks install --harness {h.id}",
            )
        ]
    out = []
    for spec, on, detail in rows:
        if on is None:
            out.append(_finding(h.id, "hooks", f"{spec.file} cannot be read: {detail}", ""))
        elif not on:
            out.append(
                _finding(
                    h.id,
                    "hooks",
                    f"the {spec.name} hook is not in {spec.file}",
                    f"ddflow hooks install --harness {h.id}",
                )
            )
    return out


def _finding(hid: str, area: str, what: str, remedy: str) -> dict[str, str]:
    return {"harness": hid, "area": area, "what": what, "remedy": remedy}


def _permission_findings(repo: Path, h: Harness) -> list[dict[str, str]]:
    """A declared unattended profile that would still stall. An agent whose [autonomy] is not
    verified is no finding (nearly every shipped descriptor is that, so doctor would always
    fail) but `harness_doctor` lists it apart, so not verified never reads as fine."""
    v = PERM.verify(repo, h)
    if v.state not in ("incomplete", "stalls", "unreadable"):
        return []
    return [_finding(h.id, "permissions", v.detail, "")]


def _findings(repo: Path, h: Harness) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    registered = mcp_registered(repo, h) if h.mcp.path else True
    if registered is None:
        out.append(_finding(h.id, "mcp", f"{h.mcp.path} cannot be read", ""))
    elif not registered:
        out.append(
            _finding(
                h.id,
                "mcp",
                f"no ddflow server in {h.mcp.path}",
                f"ddflow adopt --agents {h.id}",
            )
        )
    elif why := mcp_launch_problem(repo, h):
        out.append(
            _finding(
                h.id,
                "mcp",
                f"the ddflow server in {h.mcp.path} cannot be started: {why}",
                f"ddflow adopt --agents {h.id}",
            )
        )
    for rel in h.commands.files if h.commands else {}:
        if not (Path(repo) / rel).is_file():
            out.append(
                _finding(h.id, "commands", f"{rel} is missing", f"ddflow adopt --agents {h.id}")
            )
    return out + _hook_findings(repo, h) + _permission_findings(repo, h)


def _doctor_scope(repo: Path, which: str, cfg: Config) -> tuple[list[Harness], list[str]] | str:
    """The harnesses ``harness_doctor`` looks at and the suspended-harness notes, or an error text."""
    merged = {h.id: h for h in HR.load_in(repo)}
    off = HS.suspended_ids(cfg)
    if which:
        h = merged.get(which)
        if h is None:
            return f"no harness {which!r}; known: {', '.join(merged)}"
        targets, notes = [h], ([HS.note(which)] if which in off else [])
    else:
        adopted = set(AD.adopted_agents(repo))
        targets, notes = [x for x in merged.values() if x.id in adopted], []
    stale = HS.doctor_notes(repo, cfg)
    return targets, notes + [n for n in stale if not which or n.startswith(f"{which}:")]


def _approval_notes(checked: list[Harness]) -> tuple[dict[str, str], str]:
    """Agents whose project-server approval ddflow cannot read: listed apart, never as a pass."""
    found = {
        h.id: h.mcp.approve_hint
        for h in checked
        if h.mcp.approve_hint and not h.mcp.approve_file and h.mcp.path
    }
    return found, "".join(f"\nMCP approval NOT VERIFIED for {k}: {v}" for k, v in found.items())


def harness_doctor(repo: Path, which: str = "") -> O.Outcome:
    """Drift for ``which``, or for every agent this project was adopted for.

    A SUSPENDED harness (`[harness].suspended`) is not checked for drift: ddflow installs and
    updates nothing for it, so a missing server is not a defect. It is noted instead, with the
    config file an earlier adopt wrote (nothing deletes it)."""
    cfg = Config.load(repo)
    scope = _doctor_scope(repo, which, cfg)
    if isinstance(scope, str):
        return O.failed("harness_doctor", scope)
    targets, notes = scope
    off = HS.suspended_ids(cfg)
    checked = [t for t in targets if t.id not in off]
    found = [f for h in checked for f in _findings(repo, h)]
    unchecked = [h.id for h in checked if PERM.verify(repo, h).state == "unverified"]
    approvals, approval_note = _approval_notes(checked)
    perm_note = (
        f"unattended permissions NOT VERIFIED for: {', '.join(unchecked)}" if unchecked else ""
    )
    note_text = "".join(f"\nnote: {n}" for n in notes) + approval_note
    if not found:
        msg = f"{len(checked)} harness(es) checked: nothing is broken"
        msg += (f"; {perm_note}" if perm_note else "") + note_text
        return O.ok(
            "harness_doctor",
            findings=[],
            notes=notes,
            message=msg,
            permissions_unverified=unchecked,
            mcp_approval_unverified=approvals,
        )
    lines = [
        f"{f['harness']}: {f['what']}" + (f"  -> {f['remedy']}" if f["remedy"] else "")
        for f in found
    ]
    return O.Outcome(
        kind="harness_doctor",
        data={
            "findings": found,
            "notes": notes,
            "message": "\n".join([*lines, *([perm_note] if perm_note else [])]) + note_text,
            "permissions_unverified": unchecked,
            "mcp_approval_unverified": approvals,
        },
        exit=O.FAIL,
        reason=f"{len(found)} finding(s)",
    )


def harness_facts(agent: str = "", unverified: bool = False, repo: Path | None = None) -> O.Outcome:
    """The facts table: every descriptor value and control-plane fact with status, source,
    version and date. `unverified` keeps only the leads and adds the sections left out
    (NOT VERIFIED). `repo` is the project whose control-plane overrides apply."""
    try:
        planes = PF.load(repo)
    except PF.FactsError as e:
        return O.failed("harness_facts", str(e))
    if agent and HR.get(agent) is None and agent not in PF.ids(planes):
        known = ", ".join([*HR.ids(), *PF.ids(planes)])
        return O.failed("harness_facts", f"no harness or plane {agent!r}; known: {known}")
    harness = HR.get(agent) if agent else None
    targets = [harness] if harness else [] if agent else list(HR.load())
    rs = [r for h in targets for r in HF.rows(h, absent=unverified)]
    if not harness:
        rs += PF.rows(planes, agent)
    if unverified:
        rs = [r for r in rs if r["status"] == "unverified"]
    return O.ok("harness_facts", facts=rs, message=HF.table(rs))


def harness_view(
    repo: Path,
    *,
    what: str = "list",
    id: str = "",
    unverified: bool = False,
    family: str = "",
    title: str = "",
    directory: str = "",
    run: bool = False,
    agent: str = "",
) -> O.Outcome:
    """The views behind one entry point (the CLI verb and the MCP action)."""
    if what in ("suspend", "resume"):
        return harness_suspension(repo, what, id, agent)
    if what in ("add", "lint", "test", "probe"):
        return _author(repo, what, id, family, title, directory, run)
    if what == "facts":
        return harness_facts(id, unverified, repo)
    if what == "list":
        return harness_list(repo)
    if what == "show":
        return harness_show(repo, id) if id else O.failed("harness", "show needs a harness id")
    if what == "doctor":
        return harness_doctor(repo, id)
    return O.failed(
        "harness",
        f"unknown view {what!r}: list, show, doctor, facts, add, lint, test, probe, suspend or resume",
    )


def harness_suspension(repo: Path, what: str, hid: str, agent: str = "") -> O.Outcome:
    """`suspend` | `resume` one harness: the `[harness].suspended` knob, written through
    `configure` (the same route as `ddflow config --set`: validated, logged, restorable)."""
    kind = f"harness_{what}"
    if not hid:
        return O.failed(kind, f"{what} needs a harness id")
    if hid not in {h.id for h in HR.load_in(repo)}:
        return O.failed(kind, f"no harness {hid!r}; known: {', '.join(HR.ids())}")
    cur = list(Config.load(repo).harness.suspended)
    new = [*cur, hid] if what == "suspend" and hid not in cur else cur
    if what == "resume":
        new = [x for x in cur if x != hid]
    if new == cur:
        word = "already suspended" if what == "suspend" else "not suspended"
        return O.ok(kind, id=hid, suspended=cur, message=f"{hid} is {word}; nothing changed")
    out = configure(repo, ConfigEdit(set=HS.KNOB, value=json.dumps(new)), agent=agent)
    if out.exit != O.OK:
        return out
    msg = (
        f"{hid}: {HS.note(hid)}"
        if what == "suspend"
        else f"{hid}: support resumed; `ddflow adopt --agents {hid}` installs it"
    )
    return O.ok(kind, id=hid, suspended=new, message=msg)


def _author(repo: Path, what: str, id: str, family: str, title: str, directory: str, run: bool):
    """add | lint | test | probe (`harness_drv`): authoring, one descriptor at a time."""
    if not id:
        return O.failed("harness", f"{what} needs a harness id (or a descriptor file)")
    if what == "add":
        return harness_add(repo, id, family, title, directory)
    if what == "lint":
        return harness_lint(repo, id)
    if what == "test":
        return harness_test(repo, id)
    return harness_probe(repo, id, run)
