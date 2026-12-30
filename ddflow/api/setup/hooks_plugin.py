"""``hooks install|uninstall --harness <id>`` for a plugin-style harness (kilo, opencode).

The writer is ``services.swarm.projectplugin``; this is its API half: the descriptor's events
and file, the consent check (a person approves the template digest once), and the outcome.
Uninstall needs no consent and removes only the file ddflow wrote.
"""

from __future__ import annotations

from pathlib import Path

from ...adapters.fs import which
from ...core import outcome as O
from ...infra.paths import launch_parent, launch_python
from ...services import enforce as E
from ...services.harnessreg import Harness
from ...services.install_info import running_from_source
from ...services.swarm import projectplugin as PP
from .._base import _load

#: Run a script that needs its package root named while that root is there, else the `ddflow`
#: on PATH: the plugin tries the next candidate only when one cannot START.
_WHILE_ROOT = (
    "import os, sys; root, script, *args = sys.argv[1:]; "
    "live = os.path.isfile(os.path.join(root, 'ddflow', '__init__.py')); "
    "os.environ['PYTHONPATH'] = root if live else ''; exe = script if live else 'ddflow'; "
    "os.execvp(exe, [exe, *args])"
)


def launchers() -> list[dict]:
    """The ways to start THIS ddflow, tried in order at run time (no shell): the launcher found at
    install time, then `ddflow` on PATH. A missing ddflow is skipped, never a failed turn.

    None of them imports from the directory the plugin runs in (bug Bdd1a984d38): `-P` for
    `-m`, PYTHONSAFEPATH for a script, and PYTHONPATH as `command_line` sets it."""
    script = which("ddflow")
    if script and not running_from_source():
        path = E.script_pythonpath(script)
        argv = [str(launch_python()), "-E", "-P", "-c", _WHILE_ROOT, path, script]
        first = {"argv": argv if path else [script], "env": {"PYTHONSAFEPATH": "1"}}
        first["env"]["PYTHONPATH"] = path
    else:
        first = {
            "argv": [str(launch_python()), "-P", "-m", "ddflow"],
            "env": {"PYTHONPATH": str(launch_parent())},
        }
    # every candidate ends in the subcommand: the plugin appends `<event> --harness <id>`
    return [
        {**c, "argv": [*c["argv"], "hooks", "run"]}
        for c in (first, {"argv": ["ddflow"], "env": {"PYTHONPATH": "", "PYTHONSAFEPATH": "1"}})
    ]


def _session_var(h: Harness) -> str:
    """The variable the plugin sets in shell commands, "" when the client needs none set."""
    return h.env.session_id[0] if h.env and h.env.plugin_export else ""


def consent_data(h: Harness, cfg) -> str:
    """What this install would write into the plugin's placeholders, for the consent preview."""
    hk = h.hooks
    timeout = cfg.hooks.plugin_timeout_s if cfg is not None else None
    return PP.data_preview(launchers(), h.id, dict(hk.events), timeout, _session_var(h))


def apply(repo: Path, h: Harness, action: str) -> O.Outcome:
    hk = h.hooks
    if hk is None or hk.style != "plugin":
        return O.failed("hooks", f"{h.id}: not a plugin-style harness")
    if action not in ("install", "uninstall"):
        return O.failed("hooks", f"unknown hooks action {action!r} for a plugin harness")
    try:
        path = PP.path_for(repo, hk.file)
        if action != "install":
            msg = PP.uninstall(path)
            return O.ok("hooks", message=msg, installed=E.installed(repo))
        _log, cfg, st = _load(repo, "")
        why = PP.missing_consent(h.id, st, consent_data(h, cfg))
        if why:
            return O.refused("hooks", why, message=why, installed=E.installed(repo))
        timeout = cfg.hooks.plugin_timeout_s if cfg is not None else None
        text = PP.render(launchers(), h.id, dict(hk.events), timeout, _session_var(h))
        msg = PP.install(path, text)
    except (ValueError, OSError) as exc:
        return O.failed("hooks", str(exc), message=str(exc), installed=E.installed(repo))
    return O.ok("hooks", message=msg, installed=E.installed(repo))
