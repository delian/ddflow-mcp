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

#: What an agent's environment may still say although a file write of it needs a person, each with
#: the values (None: any). A scope of `full` runs MORE; the harness names its own model family.
OPEN: dict[str, tuple[Any, ...] | None] = {
    "ci.tests_scope": ("full",),
    "gates.unit_tests_scope": ("full",),
    "agent.family": None,
    # Checks a test suite of ddflow itself turns off for every command it starts, the agents' too.
    # None of them lets a command run or a gate pass: who the author is, where a suite is
    # contained, whether a red test is also measured on the base.
    "lease.claim_needs_author": (False,),
    "ci.suite_scope": ("off",),
    "baseline.measure": ("off",),
}


def _open(key: str, value: Any) -> bool:
    return key in OPEN and (OPEN[key] is None or value in OPEN[key])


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
        if not _open(key, value) and CG.problem(before, after):
            refused.append(key)
    return refused
