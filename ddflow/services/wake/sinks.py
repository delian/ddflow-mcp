"""The wake port (CO-wake-sinks): one `wake(target, reason, payload)` that delivers to the
sink `[wake]` selects, and records the outcome (`wake.sent` / `wake.failed` / unavailable).

A sink is a machine's way to surface ONE event to a person or agent. Reuses the
`DX-wake-waiters` lease-release wake: it only changes HOW a wake is delivered (through the
capability this machine actually has), not WHAT is waited on."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

from ...adapters import env as AENV
from ...core import outcome as O
from ...services import cmdrunner as CR
from ...services import inbox as IB
from ...services.sessions._record import redact

#: The environment variable each `[wake].command` placeholder reads.
_VARS = {
    "target": "DDFLOW_WAKE_TARGET",
    "reason": "DDFLOW_WAKE_REASON",
    "payload": "DDFLOW_WAKE_PAYLOAD",
}
#: Sinks that reach only whoever reads this process's own stdout: a detached process has nobody.
STDOUT_SINKS = ("watch", "monitor")
_PLACEHOLDER = re.compile(r"\{(target|reason|payload)\}|\{\{|\}\}")


def _template(command: str) -> str:
    """`command` with each placeholder replaced by a reference to its environment variable,
    quoted for the shell context it sits in (none: double-quoted; single quotes: closed and
    reopened around it; double quotes: bare). The value itself never reaches the shell's
    parser, so it cannot be executed whatever the operator's quoting. `{{`/`}}` are the
    literal braces, as `str.format` had them."""
    out: list[str] = []
    quote = ""  # "", "'" or '"'
    i = 0
    while i < len(command):
        m = _PLACEHOLDER.match(command, i)
        if m:
            tok = m.group(0)
            if tok in ("{{", "}}"):
                out.append(tok[0])
            else:
                ref = "$" + _VARS[m.group(1)]
                out.append({"": f'"{ref}"', '"': ref, "'": f"'\"{ref}\"'"}[quote])
            i = m.end()
            continue
        c = command[i]
        if c == "\\" and quote != "'" and i + 1 < len(command):
            out.append(command[i : i + 2])
            i += 2
            continue
        if quote == "":
            quote = c if c in "'\"" else ""
        elif c == quote:
            quote = ""
        out.append(c)
        i += 1
    return "".join(out)


def _bounded(cfg, payload: str) -> str:
    """The wake payload, redacted and cut: no secret may leave the machine, and no payload is
    unbounded (CO-wake-sinks acceptance)."""
    clean, _n = redact(payload, cfg)
    cap = max(1, int(cfg.wake.max_payload_chars))
    return clean if len(clean) <= cap else clean[:cap]


def _inbox(repo: Path, to: str, text: str, target: str) -> str:
    _, why = IB.send(repo, to, text, reason="message", sender="ddflow", item=target)
    return why


def deliver(repo: Path, cfg, target: str, reason: str, payload: str) -> str:
    """Run the selected sink; "" when the wake left, else why it failed."""
    sink = cfg.wake.sink
    text = _bounded(cfg, payload)
    if sink == "command":
        if not cfg.wake.command:
            return "sink 'command' has no command in [wake]"
        env = AENV.DEFAULT.snapshot()
        env.update(DDFLOW_WAKE_TARGET=target, DDFLOW_WAKE_REASON=reason, DDFLOW_WAKE_PAYLOAD=text)
        # The operator's own line, run by the one sanctioned runner (bounded; its output is not kept).
        run = CR.CommandRunner(max_output=2000).run(
            CR.Declared(_template(cfg.wake.command), "wake.command"),
            env=env,
            timeout_s=float(cfg.wake.command_timeout_s),
            check_installed=False,
        )
        if not run.ran:
            return run.reason
        return "" if run.code == 0 else f"the command exited {run.code}"
    if sink == "inbox":
        if not cfg.wake.inbox_agent:
            return "sink 'inbox' has no inbox_agent in [wake]"
        return _inbox(repo, cfg.wake.inbox_agent, text, target)
    if sink == "steer":
        if not cfg.wake.steer:
            return "sink 'steer' has no steer file in [wake]"
        with Path(cfg.wake.steer).open("a", encoding="utf-8") as fh:
            fh.write(f"{target} {reason} {text}\n")
        return ""
    if sink in STDOUT_SINKS:
        sys.stdout.write(f"{target} {reason} {text}\n")
        sys.stdout.flush()
        return ""
    return f"no sink of kind {sink!r}" if sink else ""


def wake(
    log: Any, cfg, repo: Path, target: str, reason: str, payload: str, *, agent: str = ""
) -> O.Outcome:
    """Deliver one wake to the selected sink and record it. `unavailable` when no sink is
    selected; `wake.failed` when the selected sink could not deliver; `wake.sent` on success."""
    sink = cfg.wake.sink
    if not sink:
        log.append("wake.unavailable", target, {"reason": reason})
        return O.nothing("wake", "no sink selected in [wake]", id=target)
    try:
        why = deliver(repo, cfg, target, reason, payload)
    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
    ) as exc:  # a delivery failure is a wake.failed, never a raised error
        why = f"{type(exc).__name__}: {exc}"
    log.append(
        "wake.failed" if why else "wake.sent",
        target,
        {"kind": sink, "reason": reason, **((why and {"fail": why}) or {})},
    )
    if why:
        return O.failed("wake", why, id=target)
    return O.ok("wake", id=target, sink=sink)
