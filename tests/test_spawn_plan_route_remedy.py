"""An unknown --route names a command that exists (B1bc799125d).

`_route_checks` refused with next 'ddflow models --help', but there is no `models` command: the
catalog's routes are listed by `ddflow model list`.
"""

from __future__ import annotations

import shlex
from types import SimpleNamespace

from ddflow.services.spawn import plan as P
from ddflow.surfaces.cli import build_parser


def test_an_unknown_route_names_a_real_command_that_lists_the_routes():
    p = P.Plan(worker="kilo", master="")
    P._route_checks(
        P.Spec(worker="kilo", route="no-such-route"),
        SimpleNamespace(route=None, remote=False, brief_problem=""),
        p,
    )
    (refusal,) = [r for r in p.refused if r["code"] == "route_unknown"]
    nxt = refusal["next"]
    assert nxt.startswith("ddflow model list"), nxt
    argv = shlex.split(nxt.split("  ")[0])[1:]
    parsed = build_parser().parse_args(argv)  # argparse exits on an unknown command
    assert parsed is not None
