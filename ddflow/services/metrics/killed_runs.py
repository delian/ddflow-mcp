"""``ddflow metrics killed``: which runs were cut off by a signal, by whom, and what it cost.

A gate run or review ended by SIGTERM/SIGHUP/SIGINT, or a gate command that died of a signal,
records ``evidence.kill`` (`services.gates.kill_facts`). This folds the log once and groups the
kills by sender name and gate, with the minutes of work lost (``lost_s``). A kill recorded
before the facts existed (only ``terminated_by``, or a negative ``exit``) is counted with the
sender ``unknown (not recorded)``: never dropped, never guessed. The fix of the kills is chosen
from this table (detach, a handler, the harness timeout): KL-kill-cause.
"""

from __future__ import annotations

import signal
from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from ...config import Config
from ...core import clock
from ...core.cutoff import CUT_OFF
from ...core.events import Event

OUTCOME_KINDS = ("gate.unavailable", "gate.partial")
#: A sender comm for a kill recorded before sender facts, or whose sender nobody can read.
NOT_RECORDED = "unknown (not recorded)"
UNREADABLE = "unknown"


def _facts_of(evidence: dict[str, Any]) -> dict[str, Any] | None:
    """The kill an outcome's evidence records, normalised; None when it records none."""
    kill = evidence.get("kill")
    if isinstance(kill, dict) and kill.get("signal"):
        sender_comm = str(kill.get("sender_comm") or UNREADABLE)
        sender_pid = int(kill.get("sender_pid") or 0)
        sender = kill.get("sender")
        known = sender == "known" if sender else sender_comm not in (UNREADABLE, "unreadable")
        return {
            "signal": str(kill["signal"]),
            "sender_comm": sender_comm,
            "sender_pid": sender_pid,
            "owner_alive": kill.get("owner_alive"),
            "lost_s": max(0.0, float(kill.get("lost_s") or 0.0)),
            "recorded": sender_pid > 0 and known,
        }
    if name := evidence.get("terminated_by"):
        return {
            "signal": str(name),
            "sender_comm": NOT_RECORDED,
            "sender_pid": 0,
            "owner_alive": None,
            "lost_s": 0.0,
            "recorded": False,
        }
    code = evidence.get("exit")
    if isinstance(code, int) and not isinstance(code, bool) and code < 0:
        try:
            name = signal.Signals(-code).name
        except ValueError:
            return None
        if name in CUT_OFF:
            lost = max(
                0.0,
                float(evidence.get("elapsed_s") or 0.0) - float(evidence.get("waited_s") or 0.0),
            )
            return {
                "signal": name,
                "sender_comm": NOT_RECORDED,
                "sender_pid": 0,
                "owner_alive": None,
                "lost_s": lost,
                "recorded": False,
            }
    return None


def collect(events: Sequence[Event], floor: float | None = None) -> list[dict[str, Any]]:
    """Every killed run in the log (since ``floor`` epoch seconds), oldest first."""
    rows: list[dict[str, Any]] = []
    for ev in events:
        if ev.kind not in OUTCOME_KINDS:
            continue
        at = clock.epoch(ev.ts)
        if floor is not None and at < floor:
            continue
        data = ev.data if isinstance(ev.data, dict) else {}
        evidence = data.get("evidence")
        facts = _facts_of(evidence) if isinstance(evidence, dict) else None
        if facts is None:
            continue
        rows.append({**facts, "gate": str(data.get("gate") or ""), "item": ev.subject, "at": at})
    rows.sort(key=lambda r: r["at"])
    return rows


def build(events: Sequence[Event], cfg: Config, now: float, since: float | None) -> dict[str, Any]:
    """The killed-run report: totals, by sender comm and by gate, with the lost seconds."""
    rows = collect(events, since)
    top = int(cfg.metrics.top)
    by_sender: dict[str, dict[str, Any]] = defaultdict(lambda: {"runs": 0, "lost_s": 0.0})
    by_gate: dict[str, dict[str, Any]] = defaultdict(lambda: {"runs": 0, "lost_s": 0.0})
    by_pair: dict[tuple[str, str], dict[str, Any]] = defaultdict(lambda: {"runs": 0, "lost_s": 0.0})
    by_signal: dict[str, int] = defaultdict(int)
    for r in rows:
        for bucket in (
            by_sender[r["sender_comm"]],
            by_gate[r["gate"]],
            by_pair[(r["sender_comm"], r["gate"])],
        ):
            bucket["runs"] += 1
            bucket["lost_s"] += r["lost_s"]
        by_signal[r["signal"]] += 1

    def table(d: dict, key: str) -> list[dict[str, Any]]:
        out = [{key: k, "runs": v["runs"], "lost_s": round(v["lost_s"], 1)} for k, v in d.items()]
        return sorted(out, key=lambda x: (-x["runs"], str(x[key])))[:top]

    pairs = [
        {"sender_comm": k[0], "gate": k[1], "runs": v["runs"], "lost_s": round(v["lost_s"], 1)}
        for k, v in by_pair.items()
    ]
    pairs.sort(key=lambda x: (-x["runs"], x["sender_comm"], x["gate"]))
    return {
        "killed": len(rows),
        "with_sender_facts": sum(1 for r in rows if r["recorded"]),
        "lost_s": round(sum(r["lost_s"] for r in rows), 1),
        "by_sender": table(by_sender, "sender_comm"),
        "by_gate": table(by_gate, "gate"),
        "by_sender_gate": pairs[:top],
        "by_signal": dict(sorted(by_signal.items())),
        "since": since,
        "now": now,
    }


def has_figures(data: dict[str, Any]) -> bool:
    return bool(data["killed"])


def text(data: dict[str, Any]) -> str:
    """The report for a terminal."""
    if not data["killed"]:
        return "no gate run or review was killed by a signal in the window"
    lines = [
        f"killed runs: {data['killed']} ({data['with_sender_facts']} with a known sender), "
        f"{data['lost_s'] / 3600:.1f} h of work lost",
        "by sender:",
    ]
    lines += [
        f"  {r['sender_comm']:<28} {r['runs']:>5} runs  {r['lost_s'] / 60:>8.1f} min lost"
        for r in data["by_sender"]
    ]
    lines.append("by gate:")
    lines += [
        f"  {r['gate']:<28} {r['runs']:>5} runs  {r['lost_s'] / 60:>8.1f} min lost"
        for r in data["by_gate"]
    ]
    lines.append("by signal: " + ", ".join(f"{k} {v}" for k, v in data["by_signal"].items()))
    return "\n".join(lines)
