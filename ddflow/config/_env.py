"""The environment layer: `DDFLOW_<SECTION>_<KNOB>`, read last, and who may loosen with it.

A variable in front of a command is the caller's own word, so for an agent it must not lift a
setting only a person may loosen (B7307befedc). Which settings those are, and whether the caller
is an agent, is not this layer's knowledge: `services.identity` registers the judge
(`judged_by`), and a value the judge names is put back to what the files say, and said.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import fields
from typing import Any

from ..config_sections._docs import RENAMED
from ._warn import warn_ignored_env

#: ``(cfg, below, env)`` (``cfg`` a `Config`: importing it here would be a cycle) -> the keys whose environment value may not stand. ``below`` maps each
#: key the environment set to the value and the source it had from the files; ``env`` is the
#: mapping a caller gave `Config.load`, None for this process's own environment.
Judge = Callable[[Any, Mapping[str, tuple[Any, str]], Mapping[str, str] | None], list[str]]
_judges: list[Judge] = []


def judged_by(judge: Judge) -> None:
    """Register what decides which environment values may not stand (one per process)."""
    _judges[:] = [judge]


def variable(key: str) -> str:
    """The variable that sets ``key`` (`lease.ttl_s` -> `DDFLOW_LEASE_TTL_S`)."""
    return "DDFLOW_" + key.replace(".", "_").upper()


def _collect(cfg: Any, env: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    data: dict[str, dict[str, Any]] = {}
    for old in RENAMED:  # an old key's variable still works (D-compat); the new one wins
        if (name := variable(old)) in env:
            sec, _, knob = old.partition(".")
            data.setdefault(sec, {})[knob] = env[name]
    for sec in cfg._sections():
        for f in fields(getattr(cfg, sec)):
            if (name := variable(f"{sec}.{f.name}")) in env:
                data.setdefault(sec, {})[f.name] = env[name]
    return data


def apply(cfg: Any, env: Mapping[str, str], *, own: bool) -> None:
    """Lay the environment over ``cfg``, then take back what the caller may not loosen. ``own``:
    ``env`` is this process's environment, not a mapping somebody passed."""
    data = _collect(cfg, env)
    if not data:
        return
    held = {
        f"{sec}.{f.name}": (getattr(getattr(cfg, sec), f.name), cfg.sources[f"{sec}.{f.name}"])
        for sec in cfg._sections()
        for f in fields(getattr(cfg, sec))
    }
    cfg._apply(data, "env")
    cfg._env_below = {k: v for k, v in held.items() if cfg.sources[k] == "env"}
    settle(cfg, None if own else env)


def settle(cfg: Any, env: Mapping[str, str] | None = None) -> None:
    """Put back every environment value the judge names: at load, and again when the caller turns
    out to be an agent only afterwards (`identity.bind`, for a typed `--agent`)."""
    if not _judges or not cfg._env_below:
        return
    for key in _judges[0](cfg, cfg._env_below, env):
        sec, _, knob = key.partition(".")
        value, source = cfg._env_below.pop(key)
        setattr(getattr(cfg, sec), knob, value)
        cfg.sources[key] = source
        warn_ignored_env(key, variable(key))
