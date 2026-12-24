"""Which environment values an agent's command may not use: the ones `config_guard` would refuse
in a file (B7307befedc). Judged by the result, one variable at a time, so a value that tightens, or
that the guard does not name, still works for one command.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
from typing import Any

from ...config import Config
from . import config_guard as CG


def loosened(cfg: Config, below: Mapping[str, tuple[Any, str]]) -> list[str]:
    """The keys of ``below`` (what the files say, for each knob the environment set) whose value
    now in ``cfg`` needs a person. The files' values are the start; each change is judged alone."""
    before = {sec: asdict(getattr(cfg, sec)) for sec in {k.partition(".")[0] for k in below}}
    now = {}
    for key, (value, _source) in below.items():
        sec, _, knob = key.partition(".")
        now[key] = before[sec][knob]
        before[sec][knob] = value
    refused = []
    for key, value in now.items():
        sec, _, knob = key.partition(".")
        after = {**before, sec: {**before[sec], knob: value}}
        if CG.problem(before, after):
            refused.append(key)
    return refused
