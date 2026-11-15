"""The environment a gate command or the CI command is given.

A shell that exports `DDFLOW_AGENT` (every fleet agent's does) handed it to the project's
test command, and three `test_clone_id_recovery` tests that read the caller's identity failed
in the gate yet passed with the variable unset (B3a8e04ca38). The identity variables ddflow
reads are the caller's, not the suite's, so they are removed from the child's environment:
`[gates].scrub_env` names them (plus any the project adds), `[gates].keep_env` and
`[ci].keep_env` list the ones to preserve.

The caller's secrets are the second half (SEC-gate-env-secrets). Reviewer keys are exported into
the operator's shell before `ddflow review`, and a gate command is project code run through a
shell: it can read and print them, and its output lands in the committed log. A variable whose
NAME matches `[gates].secret_name_patterns` (case-blind: `_API_KEY`, `_TOKEN`, ...) is named in the
gate's evidence (`env_secret_names`, never a value) under `[gates].scrub_secret_names = warn`, the
default, and removed from the child under `on`; `off` does neither. `keep_env` preserves one.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from ..config import Config
from ..config_sections._docs import KNOB_DOCS
from ..config_sections.gates import GatesConfig

#: Names `doctor` lists before it says "(+N more)".
MAX_NAMES_SHOWN = 8

#: Variables that make git ignore the directory it is told to work in. A gate run from a git
#: hook inherits them, and then every `git init` / `git -C tmp config` / `git -C tmp commit`
#: of the project's tests acts on the repository running the gate instead of the test's own
#: (B1d82c6b76f: a stray identity, core.bare = true and "init" commits in the real repo).
#: Removed whatever `scrub_env` says; `keep_env` still preserves one.
REPO_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_QUARANTINE_PATH",
    "GIT_INTERNAL_SUPER_PREFIX",
)

#: The "active virtualenv" variables a shell exports point outside the tree to a venv the
#: caller activated (the primary checkout's `.venv`, which every fleet agent's shell sets).
#: `uv` reads them, and inside a worktree `uv run --active` / `uv pip install -e .` then
#: REPOINT the primary checkout's shared `.venv` editable install at that worktree, so the
#: next `ddflow` imports another lane's code (B682472298e). Removed from every gate child
#: so `uv` resolves the worktree's own `.venv` (`W.isolate_venv`) instead; a gate that must
#: run against a pin sets it in `gate.<id>.env` deliberately (set after `child_env`).
#: Matched case-blind: a Windows environment is case-insensitive and can hand the pin back
#: with any casing.
ACTIVE_VENV_VARS = ("VIRTUAL_ENV", "VIRTUAL_ENV_PROMPT")

#: The directory an activated venv prepends to PATH, per platform (`python -m venv` uses
#: ``bin`` on POSIX, ``Scripts`` on Windows): a bare ``pip install -e .`` in a worktree
#: resolves the activated venv's pip through PATH even with `ACTIVE_VENV_VARS` gone
#: (B682472298e).
_VENV_BIN_DIRS = ("bin", "Scripts")


def _without_venv_bin(path: str, venv: str) -> str:
    """``path`` with the entry naming ``venv``'s ``bin``/``Scripts`` directory removed."""
    try:
        roots = Path(venv).resolve()
        bins = {(roots / name).resolve() for name in _VENV_BIN_DIRS}
    except OSError:
        return path
    kept: list[str] = []
    for entry in path.split(os.pathsep):
        try:
            resolved = Path(entry).resolve()
        except OSError:
            kept.append(entry)
        else:
            if resolved not in bins:
                kept.append(entry)
    return os.pathsep.join(kept)


def _without_active_venv(env: dict[str, str], ambient: Mapping[str, str]) -> dict[str, str]:
    """``env`` without the active-venv pin: `ACTIVE_VENV_VARS` gone, and the activated venv's
    ``bin``/``Scripts`` directory removed from every PATH-shaped key (an activated venv
    prepends its bin dir to PATH, so its pip would still repoint the shared editable install
    with the vars gone; on Windows the key may be any casing of ``Path``, and more than one
    case variant can coexist). The venv is also read from ``ambient``: `[gates].scrub_env` may
    already have removed `VIRTUAL_ENV` from ``env`` while the venv's bin is still first on
    PATH. This is applied to the already-kept/scrubbed ``env`` and is NOT subject to
    `keep_env`: `keep_env` subtracts a kept name from the scrub set, never from this safety
    scrub, so an explicitly kept active-venv variable is still dropped (see `child_env`)."""
    out = {k: v for k, v in env.items() if k.upper() not in ACTIVE_VENV_VARS}
    venv = next(
        (v for k, v in env.items() if k.upper() == "VIRTUAL_ENV"),
        ambient.get("VIRTUAL_ENV", ""),
    )
    if venv:
        for path_key in tuple(k for k in out if k.upper() == "PATH"):
            out[path_key] = _without_venv_bin(out[path_key], venv)
    return out


def _ambient(base: Mapping[str, str] | None) -> Mapping[str, str]:
    """``base``, or the process environment: the one place this module reads it."""
    return os.environ if base is None else base


def own_setting_names() -> frozenset[str]:
    """The environment variable each declared knob is read from (`DDFLOW_<SECTION>_<KNOB>`): a
    setting of ddflow's, not a secret, whatever its name contains. Only these: a `DDFLOW_`-prefixed
    name that is no knob (`DDFLOW_MY_API_KEY`) is a variable like any other."""
    return frozenset("DDFLOW_" + k.replace(".", "_").upper() for k in KNOB_DOCS)


def secret_names(
    base: Mapping[str, str], gates: GatesConfig, keep: Iterable[str] = ()
) -> list[str]:
    """The names in ``base`` that look like secrets (a case-blind pattern of
    `[gates].secret_name_patterns` is part of the name), without the kept ones and without those
    `scrub_env` or `REPO_VARS` already remove, and without the environment variable of a declared
    knob (`DDFLOW_GATES_SCRUB_SECRET_NAMES` contains `_SECRET`, and a nested ddflow must keep it). Names only: a value never passes through here."""
    own = own_setting_names()
    pats = [p.upper() for p in gates.secret_name_patterns if p]
    skip = set(keep) | set(gates.keep_env) | set(gates.scrub_env) | set(REPO_VARS)
    return sorted(
        k
        for k in base
        if k not in skip and k.upper() not in own and any(p in k.upper() for p in pats)
    )


def env_evidence(cfg: Config | None, base: Mapping[str, str] | None = None) -> dict[str, Any]:
    """What a gate's evidence says about the secret-shaped variables: the mode used, and (unless
    `off`) their NAMES: the visible ones under `warn`, the removed ones under `on`. It is the view of
    a gate command (`[gates].keep_env` applies); the CI command is a gate too (`ddflow ci run`), and its
    own `[ci].keep_env` is applied by `child_env(..., ci=True)` inside that run."""
    gates = cfg.gates if cfg is not None else GatesConfig()
    out: dict[str, Any] = {"env_secret_mode": gates.scrub_secret_names}
    if gates.scrub_secret_names != "off":
        out["env_secret_names"] = secret_names(_ambient(base), gates)
    return out


def doctor_notes(st: Any, cfg: Config) -> list[str]:
    """One note naming the secret-shaped variables gate runs recorded as visible to the command
    (`env_secret_names` under `warn`); empty once the project scrubs them or turns the check off."""
    if cfg.gates.scrub_secret_names != "warn":
        return []
    seen: set[str] = set()
    for it in st.items.values():
        for g in it.gates.values():
            ev = g.evidence if isinstance(getattr(g, "evidence", None), dict) else {}
            if ev.get("env_secret_mode") == "warn":
                seen.update(n for n in ev.get("env_secret_names") or [] if isinstance(n, str))
    if not seen:
        return []
    shown = sorted(seen)[:MAX_NAMES_SHOWN]
    more = f" (+{len(seen) - len(shown)} more)" if len(seen) > len(shown) else ""
    return [
        f"gate commands ran with secret-shaped variables in their environment: {', '.join(shown)}{more}; "
        "`ddflow config --set gates.scrub_secret_names on` removes them from every gate child and the CI "
        "command ([gates].keep_env preserves one, [ci].keep_env one for CI)"
    ]


def child_env(
    cfg: Config | None = None,
    base: Mapping[str, str] | None = None,
    *,
    ci: bool = False,
) -> dict[str, str]:
    """``base`` (default `os.environ`) without the scrubbed variables, `REPO_VARS` and the
    active-venv pin (`ACTIVE_VENV_VARS`), minus the kept ones; under
    `[gates].scrub_secret_names = on` also without the secret-shaped names. The active-venv
    pin is removed LAST, and `keep_env` does not preserve it: that scrub is what stops a
    worktree's gate from repointing the shared editable install (B682472298e), so a kept
    `VIRTUAL_ENV` is still dropped. A gate that must run against a pinned venv sets it in
    `gate.<id>.env` deliberately."""
    gates = cfg.gates if cfg is not None else GatesConfig()
    keep: set[str] = set(gates.keep_env)
    if ci and cfg is not None:
        keep |= set(cfg.ci.keep_env)
    env = _ambient(base)
    scrub = (set(gates.scrub_env) | set(REPO_VARS)) - keep
    if gates.scrub_secret_names == "on":
        scrub |= set(secret_names(env, gates, keep))
    return _without_active_venv({k: v for k, v in env.items() if k not in scrub}, env)
