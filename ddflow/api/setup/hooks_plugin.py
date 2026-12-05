"""``hooks install|uninstall --harness <id>`` for a plugin-style harness (kilo, opencode).

The writer is ``services.swarm.projectplugin``; this is its API half: the descriptor's events
and file, the consent check (a person approves the template digest once), and the outcome.
Uninstall needs no consent and removes only the file ddflow wrote.
"""

from __future__ import annotations

from pathlib import Path

from ...core import outcome as O
from ...services import enforce as E
from ...services.enforce.hooks import command_line
from ...services.harnessreg import Harness
from ...services.swarm import projectplugin as PP
from .._base import _load


def apply(repo: Path, h: Harness, action: str) -> O.Outcome:
    hk = h.hooks
    if hk is None or hk.style != "plugin":
        return O.failed("hooks", f"{h.id}: not a plugin-style harness")
    try:
        path = PP.path_for(repo, hk.file)
        if action != "install":
            msg = PP.uninstall(path)
            return O.ok("hooks", message=msg, installed=E.installed(repo))
        _log, _cfg, st = _load(repo, "")
        why = PP.missing_consent(h.id, st)
        if why:
            return O.refused("hooks", why, message=why, installed=E.installed(repo))
        launch = command_line(
            "hooks run", extra='"$@"', refresh=f"ddflow hooks install --harness {h.id}"
        )
        msg = PP.install(path, PP.render(launch, h.id, dict(hk.events)))
    except (ValueError, OSError) as exc:
        return O.failed("hooks", str(exc), message=str(exc), installed=E.installed(repo))
    return O.ok("hooks", message=msg, installed=E.installed(repo))
