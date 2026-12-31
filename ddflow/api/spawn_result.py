"""`ddflow spawn status <lane> --result` and `ddflow spawn wait <lane>` (AA-spawn-result).

Reads what one spawned lane handed back: the lane as `spawn status` sees it (registry entry and
the liveness of its supervisor), its events file (the worker's final message), its ONE
`lane.ended` event, the git facts of its item's branch and the item's gates, and hands them to the
pure builder (`services.spawn.result`). `wait` reads that state again every `spawn.wait_poll_s`
until the lane is over or the timeout (capped by `spawn.wait_timeout_s`) passes; it never blocks
past it and returns the call that waits again. Read-only.

Ports: the registry (`services.lanes.registry`), the event log (`_load`), git through
`infra.worktree`, the clock through `adapters.clock`. No new port, no new MCP tool: both are verbs
of the existing `spawn` command (`ddflow_spawn`, `ddflow_admin action=spawn`).
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..core import outcome as O
from ..infra import worktree as W
from ..services.lanes import ended as EN
from ..services.lanes import launch_template as T
from ..services.lanes import prepare as PR
from ..services.lanes import registry as REG
from ..services.session_note_report import SOFT_ERRORS
from ..services.spawn import result as RS
from . import spawn_run as SR
from ._base import _load
from .report import item_report


def _git(repo: Path, cfg: Any, item: Any) -> RS.Git:
    """The item's branch, its base and the commits it has ahead of that base (-1: unreadable)."""
    branch = getattr(item, "branch", "") or ""
    try:
        root = Path(W.repo_root(repo))
        base = getattr(item, "base", "") or cfg.worktree.base_ref or W.default_branch(root)
        for candidate in (base, cfg.worktree.base_ref, W.default_branch(root)):
            if (
                candidate
                and W.git(root, "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}").ok
            ):
                base = candidate  # the recorded base, else the configured one, else the default
                break
        if not branch:
            return RS.Git("", base, -1)
        r = W.git(root, "rev-list", "--count", f"{base}..{branch}")
        ahead = int(r.out) if r.ok and r.out.strip().isdigit() else -1
    except (OSError, ValueError, RuntimeError):  # not a git checkout (GitError)
        return RS.Git(branch, "", -1)
    return RS.Git(branch, base, ahead)


_NOT_KEPT = re.compile(r"(\d+) event\(s\) not kept")


def _dropped(detail: str) -> int:
    """Events the supervisor did not keep, from its end detail (``spawn_supervise``)."""
    m = _NOT_KEPT.search(detail or "")
    return int(m.group(1)) if m else 0


def _report(repo: Path, item: str, agent: str) -> tuple[str, str]:
    """(the item's report from the records, why there is none): without it the rest still counts."""
    if not item:
        return "", "the lane has no item"
    try:
        out = item_report(repo, item=item, agent=agent)
    except SOFT_ERRORS as e:
        return "", f"{type(e).__name__}: {e}"
    return out.data.get("text") or "", out.reason


def _known_errors(repo: Path, cfg: Any, template: str, harness: str) -> dict[str, str]:
    """The lane's harness's ``ran_anyway_errors`` (the harness of its end record, else of its
    template while it runs); {} when neither names a readable descriptor."""
    if not harness:
        templates, _ = T.load(repo / cfg.swarm.launch_templates_file, repo)
        harness = templates[template].harness if template in templates else ""
    desc = PR.descriptor(harness, repo) if harness else None
    return dict(desc.headless.ran_anyway_errors) if desc and desc.headless else {}


def _result(repo: Path, lane: str, agent: str) -> tuple[O.Outcome, dict[str, Any] | None]:
    if not lane:  # `status` with no lane LISTS lanes; a result is always one lane's
        return O.failed("spawn.status", "name the lane (`ddflow spawn status` lists them)"), None
    st_out = SR.status(repo, lane, agent)
    if st_out.exit != O.OK:
        return st_out, None
    data = st_out.data["lane"]
    # the raw event rows hold the worker's text unfenced: a result carries it only fenced
    data.pop("events", None)
    log, cfg, st = _load(repo, agent)
    ended = EN.ended_by_lane(log.read_all()).get(lane, ("", None))[1]
    item = st.items.get(data.get("item", ""))
    rows, whole = REG.read_events_checked(repo, lane)
    report, why = _report(repo, item.id if item else "", agent)
    res = RS.build(
        data,
        rows,
        ended,
        _git(repo, cfg, item),
        item.gates if item else {},
        result_chars=cfg.spawn.result_chars,
        dropped=_dropped(data.get("detail", "")),
        events_readable=whole,
        report=report,
        report_why=why,
    )
    known = _known_errors(
        repo, cfg, data.get("template", ""), str((ended or {}).get("harness") or "")
    )
    res["ran_anyway"] = RS.ran_anyway(rows, known)
    cut = bool(_dropped(data.get("detail", ""))) or not whole  # then the counts are lower bounds
    res["ran_anyway_lines"] = [RS.ran_anyway_line(r, at_least=cut) for r in res["ran_anyway"]]
    return st_out, res


def result(repo: Path, lane: str, agent: str = "") -> O.Outcome:
    """`spawn status <lane> --result`: the lane as `status` reads it, with its result."""
    repo = Path(repo)
    out, res = _result(repo, lane, agent)
    if res is None:
        return out
    out.data["lane"]["result"] = res
    out.data["text"] = RS.text(res)
    return out


def wait_limit(timeout_s: Any, cap: float) -> float | None:
    """The seconds a wait may block: ``timeout_s`` clamped to [0, cap] (``None``: the cap); None
    for a value that is not a finite number (the caller refuses it)."""
    try:
        asked = float(cap if timeout_s is None else timeout_s)
    except OverflowError:  # 10**400 from JSON: past the cap one way, below zero the other
        asked = float(cap) if timeout_s > 0 else 0.0
    except (ValueError, TypeError):
        return None
    return max(0.0, min(asked, cap)) if math.isfinite(asked) else None


def wait(repo: Path, lane: str, timeout_s: float | None = None, agent: str = "") -> O.Outcome:
    """`spawn wait <lane> [--timeout S]`: block until the lane is over or the timeout passes."""
    repo = Path(repo)
    _log, cfg, _st = _load(repo, agent)
    limit = wait_limit(timeout_s, cfg.spawn.wait_timeout_s)
    if limit is None:  # nan, inf, or not a number at all
        why = f"--timeout must be a finite number of seconds, not {timeout_s!r}"
        return O.refused("spawn.wait", why, lane={}, text=f"{why}; next: ddflow spawn wait {lane}")
    poll = max(1, cfg.spawn.wait_poll_s)
    deadline = CLOCK.monotonic() + limit
    while True:
        out, res = _result(repo, lane, agent)
        if res is None:
            return out
        left = deadline - CLOCK.monotonic()
        if res["over"] or left <= 0:
            break
        CLOCK.sleep(min(poll, left))
    timed_out = not res["over"]
    nxt = f"ddflow spawn wait {lane}"
    out.data["lane"].update(
        {"result": res, "timed_out": timed_out, "timeout_s": limit, "poll": nxt}
    )
    tail = f"\nstill {res['state']} after {limit:g}s; wait again: {nxt}" if timed_out else ""
    out.data["text"] = RS.text(res) + tail
    if timed_out:  # exit 2: the lane is not over, nothing to act on yet (the result so far kept)
        return O.nothing("spawn.wait", f"lane {lane} is still {res['state']}", **out.data)
    return out
