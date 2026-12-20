"""Whether a command reviewer that needs a login can tell it is signed in (Bca2a2be7be).

A vendor CLI keeps its login in the person's own home. A lane (or any run with another home)
has none, and the tool then asks for a login in the middle of the review, which ends as a slow,
unexplained failure. A reviewer may name ``login_probe``: a cheap command that exits 0 only
where the login is usable. Where it does not, the reviewer is unavailable, with the reason, before
anything is sent. Only the probe's exit code and last words are used; no login is read or copied.

Ports and adapters (service layer, no new port): the probe runs through the existing
`cmdrunner.CommandRunner`; the environment comes from the callers (the `adapters.env` port in
the review, the lane's own resolved environment in the gate preflight).
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .. import cmdrunner as CR


def gap(
    rev: Any,
    env: Mapping[str, str],
    cwd: Path | None,
    *,
    runner: Any = None,
    said_chars: int = 160,  # how much of the probe's last output is quoted in the reason
) -> str:
    """Why ``rev``'s login cannot be used from ``env``/``cwd``, "" when it can or none is asked.
    A probe that cannot run, times out or exits non-zero is a gap: could not tell is never a pass."""
    line = str(getattr(rev, "login_probe", "") or "").strip()
    if not line:
        return ""
    declared = CR.Declared(line, f"reviewer {rev.name!r} login_probe")
    done = (runner or CR.CommandRunner()).run(
        declared, cwd=cwd, env={**env, **rev.env}, timeout_s=float(rev.login_probe_timeout_s)
    )
    if done.ran and done.code == 0:
        return ""
    said = " ".join((done.err or done.out or done.reason or "").split())[-said_chars:]
    how = f"exited {done.code}" if done.ran else f"could not run ({done.kind})"
    return (
        f"login probe `{line}` {how}, so the reviewer is not signed in from here"
        + (f": {said}" if said else "")
        + " (a lane's private home holds no login; sign in there or use another reviewer)"
    )
