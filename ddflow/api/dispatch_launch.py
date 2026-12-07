"""`ddflow dispatch --launch` and `dispatch on|off|status`: dispatch mode launch.

The tick plans (`api.dispatch.dispatch`, advise only), then starts the admitted `fill` rows
through the lane BACKEND registry (`services.lanes.backend.BACKENDS`: the call names a backend,
the config names the default), one backend call per row, never a harness directly. What it
adds to the planner: the operator-only mode, the kill switch (knob and file), the per-tick cap
(`dispatch.launch_max`), the rule that only a template a person approved at its CURRENT digest
starts (an agent-written or edited template never does, whatever the backend), and one audit note
per tick. The backend's own start gate (for `spawn`: `spawn.enabled`, caps, kill file, budget,
key names) still applies to every row; a refusal skips that row. The pure decisions are `services.dispatch.launch`.
"""

from __future__ import annotations

import contextlib
import stat
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..config import Config
from ..core import outcome as O
from ..infra import fsio
from ..infra.log import EventLog
from ..services.dispatch import launch as DL
from ..services.lanes import backend as BE
from ..services.lanes import launch_template as T
from . import dispatch as _dispatch
from ._base import _load

KIND = "dispatch.launch"
LOCK = ".ddflow/local/dispatch.launch.lock"
SWITCHES = ("on", "off", "status")


def _kill_path(repo: Path, cfg: Any) -> Path:
    return Path(repo) / cfg.dispatch.kill_file


def _kill_state(repo: Path, cfg: Any) -> dict[str, Any]:
    return {
        "enabled": cfg.dispatch.enabled,
        "kill_file": cfg.dispatch.kill_file,
        "kill_file_present": _kill_path(repo, cfg).exists(),
        "mode": cfg.dispatch.mode,
    }


MARKER = "dispatch launching is off"
KILL_TEXT = f"{MARKER}: remove this file or `ddflow dispatch on`\n"


def _is_marker(path: Path) -> bool:
    """True when ``path`` is exactly the kill file ddflow writes. Any other file (empty, a typo'd
    tracked file, a symlink, a FIFO, a file that quotes the text) is never overwritten or removed.
    A bare `touch` file still blocks launching; remove it by hand."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):  # lstat: a symlink or FIFO is not ours
            return False
        with path.open("rb") as fh:
            return fh.read(len(KILL_TEXT) + 1) == KILL_TEXT.encode()
    except OSError:
        return False


def _inside_repo(repo: Path, path: Path) -> bool:
    """The kill file's parent, symlinks resolved, stays under the project root, and is no loop
    (a missing parent is fine: `off` creates it)."""
    try:
        path.parent.resolve().relative_to(Path(repo).resolve())
        path.parent.stat()
    except FileNotFoundError:
        return True
    except (ValueError, OSError, RuntimeError):  # RuntimeError: a symlink loop (py<=3.12)
        return False
    return True


def switch(repo: Path, state: str, *, agent: str = "") -> O.Outcome:
    """The kill switch: `off` creates the kill file (launching stops at once), `on` removes it,
    `status` reads it. The file is a local, git-ignored marker; it needs no config write."""
    if state not in SWITCHES:
        return O.failed(
            "dispatch.switch", f"unknown switch {state!r}: one of {', '.join(SWITCHES)}"
        )
    _log, cfg, _st = _load(repo, agent)
    path = _kill_path(repo, cfg)
    if state != "status" and not _inside_repo(repo, path):
        return O.refused(
            "dispatch.switch",
            f"{cfg.dispatch.kill_file} resolves outside the project (a symlinked parent): refusing",
        )
    if state != "status" and (path.exists() or path.is_symlink()) and not _is_marker(path):
        return O.refused(
            "dispatch.switch",
            f"{cfg.dispatch.kill_file} exists and is not a kill file: refusing to change it; "
            "point dispatch.kill_file at a dedicated path, or remove a hand-made kill file yourself",
        )
    try:
        if state == "off":
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(KILL_TEXT.encode())
        elif state == "on":
            path.unlink(missing_ok=True)
    except OSError as exc:
        return O.failed("dispatch.switch", f"the kill file could not be changed: {exc}")
    facts = _kill_state(repo, cfg)
    launching = facts["mode"] == "launch" and facts["enabled"] and not facts["kill_file_present"]
    text = (
        f"dispatch launching is {'ARMED' if launching else 'off'} "
        f"(mode {facts['mode']}, enabled {facts['enabled']}, "
        f"kill file {'present' if facts['kill_file_present'] else 'absent'})"
    )
    return O.ok("dispatch.switch", text=text, launching=launching, **facts)


def _refused(refs: tuple[DL.Refusal, ...]) -> O.Outcome:
    rows = [{"code": r.code, "reason": r.reason, "next": r.next} for r in refs]
    text = "dispatch --launch refused, nothing started:\n" + "\n".join(
        f"  {r['code']}: {r['reason']}\n    next: {r['next']}" for r in rows
    )
    return O.refused(KIND, "; ".join(r["reason"] for r in rows), refused=rows, text=text)


def _template_refusal(templates: dict, st: Any, name: str) -> str:
    """ "" when a person approved ``name`` at its current digest, else why it may not start."""
    t = templates.get(name)
    if t is None:
        return f"no launch template {name!r}"
    verdict = T.approved(st, t)
    return (
        ""
        if verdict.ok
        else f"template {name!r} is not approved: {verdict.reason or 'not approved'}"
    )


def _config_refusal(repo: Path) -> str:
    """ "" while launching is still allowed by the config now; read again for each row."""
    now = Config.load(repo).dispatch
    if now.enabled and now.mode == "launch":
        return ""
    return "dispatch launching was switched off during the tick (dispatch.enabled / dispatch.mode)"


def _fresh_template_refusal(repo: Path, row: dict[str, Any], agent: str) -> str:
    """The approval and the template file read AGAIN just before the backend call, so a template
    edited after the first check does not start under the old approval (a backend still verifies
    what it resolves itself; the spawn engine does)."""
    _log, cfg, st = _load(repo, agent)
    templates, _notes = T.load(repo / cfg.swarm.launch_templates_file, repo)
    return _template_refusal(templates, st, row["agent"])


def _verified_pause_state(log: Any) -> bool | None:
    proof = _dispatch._verified_pause_checkpoint(log, lambda: _dispatch._rebuild_index(log))
    paused = None if proof is None else proof.get("paused")
    return paused if type(paused) is bool else None


def _transition_refusal(repo: Path) -> str:
    """Refuse another start once the dispatch actor drains or hard-stops."""
    if (Path(repo) / ".ddflow/local/dispatch.stop").exists():
        return "the dispatch hard-stop file appeared during the tick"
    paused = _verified_pause_state(EventLog(repo, log_cfg=Config.load(repo).log))
    if paused is True:
        return "dispatch was paused during the tick"
    if paused is None:
        return "dispatch pause state became unreadable during the tick"
    return ""


def _run_rows(
    repo: Path, name: str, rows: Any, agent: str, kill: Path
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Start each row through backend ``name``: (started, skipped). The backend gates every row
    itself (a key or endpoint refusal is per template, a cap refusal repeats), and the tick is
    bounded by `dispatch.launch_max`, so a refusal skips that row only. The dispatch kill file
    is read again before each row: `off` stops an in-flight tick at the next row."""
    started: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for row in rows:
        entry = {"item": row["item"], "template": row["agent"], "backend": name}
        why = (
            "the dispatch kill file appeared during the tick"
            if kill.exists()
            else _transition_refusal(repo)
            or _config_refusal(repo)
            or _fresh_template_refusal(repo, row, agent)
        )
        if why:
            skipped.append({**entry, "why": why})
            continue
        got = BE.call(name, "start", repo, template=row["agent"], item=row["item"], agent=agent)
        if got.exit == O.OK:
            started.append({**entry, "lane": got.data.get("lane", {})})
        else:
            skipped.append({**entry, "why": got.reason or "the backend refused", "exit": got.exit})
    return started, skipped


def launch(
    repo: Path,
    *,
    backend: str = "",
    phase: str = "",
    item: str = "",
    agent: str = "",
    now: float | None = None,
) -> O.Outcome:
    """One launching tick, one at a time per project: plan and start are one step under a lock,
    so two ticks cannot both see the same free slot (the plan reserves nothing itself)."""
    repo = Path(repo)
    held = contextlib.ExitStack()
    try:  # only the ACQUISITION may time out here; a lock timeout inside the tick is its own
        held.enter_context(
            fsio.file_lock(repo / LOCK, Config.load(repo).dispatch.launch_lock_wait_s)
        )
    except fsio.LockTimeout:
        return O.refused(
            KIND,
            "another dispatch --launch tick holds the launch lock",
            text="another dispatch --launch tick is running; run this one again when it ends",
        )
    with held:
        return _tick(repo, backend, phase, item, agent, now)


def _tick(
    repo: Path,
    backend: str,
    phase: str,
    item: str,
    agent: str,
    now: float | None,
) -> O.Outcome:
    """One launching tick: the admitted starts, run through ``backend`` (default
    `dispatch.backend`), at most `dispatch.launch_max` of them."""
    log, cfg, st = _load(repo, agent)
    now = CLOCK.wall() if now is None else now
    name = backend or cfg.dispatch.backend
    gate = DL.Gate(
        mode=cfg.dispatch.mode,
        enabled=cfg.dispatch.enabled,
        kill_file_present=_kill_path(repo, cfg).exists(),
        launch_max=cfg.dispatch.launch_max,
    )
    if refs := DL.refusals(gate):
        return _refused(refs)
    be = BE.backend_for(name, "start")
    if isinstance(be, O.Outcome):
        return be
    if "start" not in be.verbs:
        return O.nothing(KIND, f"lane backend {name!r} cannot start lanes", unavailable=True)
    planned = _dispatch.dispatch(
        repo, mode="plan", phase=phase, item=item, agent=agent, briefs=False, now=now
    )
    if planned.exit != O.OK:
        return planned
    pause_proof = _verified_pause_state(log)
    if pause_proof is None:
        reason = "could not prove dispatch pause state before launching"
        return O.refused(KIND, reason, text=reason)
    templates, _notes = T.load(repo / cfg.swarm.launch_templates_file, repo)
    usable: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for row in planned.data["starts"]:  # an unusable template must not spend a launch_max slot
        why = _template_refusal(templates, st, row["agent"])
        if why:
            skipped.append({"item": row["item"], "template": row["agent"], "why": why})
        else:
            usable.append(row)
    picked = DL.pick(usable, gate.launch_max)
    started, refused = _run_rows(repo, name, picked.take, agent, _kill_path(repo, cfg))
    skipped += refused
    held = [
        {"item": r["item"], "template": r["agent"], "why": "dispatch.launch_max"}
        for r in picked.held
    ]
    text = (
        f"dispatch --launch via {name}: started {len(started)}, skipped {len(skipped)}, "
        f"held {len(held)}"
        + "".join(f"\n  started {s['item']} on {s['template']}" for s in started)
        + "".join(f"\n  skipped {s['item']}: {s['why']}" for s in skipped)
    )
    log.append(
        "session.note",
        cfg.agent.id or log.agent_id or "swarm",
        {
            "text": text,
            "source": KIND,
            "backend": name,
            "started": [s["item"] for s in started],
            "skipped": [s["item"] for s in skipped],
        },
    )
    return O.ok(KIND, text=text, backend=name, started=started, skipped=skipped, held=held)


def route(
    repo: Path,
    *,
    state: str = "",
    launch_it: bool = False,
    backend: str = "",
    tick: bool = False,
    phase: str = "",
    item: str = "",
    agent: str = "",
    since: str = "",
    pause: bool | None = None,
) -> O.Outcome:
    """The one entry of the `dispatch` command: the kill switch, a launching tick, or the plan."""
    if state:
        return switch(repo, state, agent=agent)
    if launch_it:
        if pause is not None:
            reason = (
                "ddflow dispatch --launch cannot also set --pause or --resume; "
                "pause/resume first, then choose launch separately."
            )
            return O.refused("dispatch", reason, text=reason)
        return launch(repo, backend=backend, phase=phase, item=item, agent=agent)
    return _dispatch.dispatch(
        repo,
        mode="tick" if tick else "plan",
        phase=phase,
        item=item,
        agent=agent,
        since=since,
        pause=pause,
    )
