"""The one detached run that records a base sha's known-red set (GM-baseline-wire).

``python -m ddflow.services.baseline_measure <repo> <sha> <command>`` runs the unit_tests
command whole on a scratch checkout of ``sha``, re-runs every failure alone there, and stores the
result with `baseline_store`. A failure that passes alone failed under the load of the full run:
it is recorded ``flaky``, never as baseline-red. A list of failures that was cut and kept no
blob, or a run that gave no verdict, is stored incomplete, and a gate never reads an incomplete
record. The suite slot is taken by the command's own run (`gates.runner`), not here.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..config import Config
from ..infra import worktree as W
from . import baseline_store as BS
from . import baseline_wire as BW
from . import testrunner as TRN
from .gates import baseline as BL
from .gates import baseline_red as BR
from .gates import runner as G
from .gates.defs import GateDef, load_gates

RunFn = Callable[..., tuple[str, dict[str, Any]]]


def _failing(repo: Path, tree: Path, ev: dict[str, Any]) -> list[str] | None:
    """Every failing id of the full run, or None when the list was cut and no blob holds it."""
    if not ev.get("failed_tests_more"):
        return list(ev.get("failed_tests") or ())
    for where in (repo, tree):
        if ids := BL.read_full(where, ev.get("failing_ids")):
            return ids
    return None


def measure_on(repo: Path, sha: str, gdef: GateDef, run: RunFn) -> BS.Measured:
    """The base's known-red set at ``sha``: the whole command once, then each failure alone."""
    with W.scratch_tree(repo, sha, detach=True, prefix="ddflow-base.", quiet=True) as tree:
        if tree.path is None:
            return BS.Measured({}, complete=False)
        outcome, ev = run(gdef, tree.path)
        if outcome == "passed":
            # a pass that ran no test says nothing of main: never a green record
            runner = TRN.resolve(gdef.command, None, repo)
            said = "\n".join(ev.get("summary") or ()) or str(ev.get("tail", ""))
            if not said.strip() or (runner is not None and runner.ran_nothing(said)):
                return BS.Measured({}, complete=False)
            return BS.Measured({})
        ids = _failing(repo, tree.path, ev) if outcome == "failed" else None
        if not ids:
            return BS.Measured({}, complete=False)
        texts = {i: str(t) for i, t in (ev.get("failed_reasons") or {}).items()}
        red: dict[str, str] = {}
        flaky: set[str] = set()
        complete = True
        for start in range(0, len(ids), BR.CHUNK):
            part = ids[start : start + BR.CHUNK]
            ran = BR._probe(gdef, tree.path, part, run)
            if isinstance(ran, str):  # the command is no pytest: nothing says which are flaky
                complete = False
                ran = ("", [], {}, {})
            seen, sigs = ran[2], ran[3]
            for i in part:
                if seen.get(i) is False:
                    flaky.add(i)  # passed alone: it failed under load
                else:
                    red[i] = sigs.get(i) or texts.get(i, "")
        return BS.Measured(red, complete=complete, flaky=frozenset(flaky))


def main(argv: list[str]) -> int:
    """Measure ``sha`` and store it; 0 when a complete record exists afterwards. The
    single-flight marker `start_measure` made is removed however this ends."""
    if len(argv) != 3:  # noqa: PLR2004 -- repo, sha, command
        sys.stderr.write("usage: baseline_measure <repo> <sha> <command>\n")
        return 2
    repo, sha, command = Path(argv[0]), argv[1], argv[2]
    try:
        return _measure(repo, sha, command)
    finally:
        BW.marker(repo, sha, command).unlink(missing_ok=True)


def _measure(repo: Path, sha: str, command: str) -> int:
    cfg = Config.load(repo)
    gdef = load_gates(repo, cfg).get("unit_tests")
    if gdef is None or gdef.command != command:
        sys.stderr.write("the unit_tests command is not the one asked for\n")
        return 2

    def run(g: GateDef, where: Path | None = None) -> tuple[str, dict[str, Any]]:
        return G.run_command_gate(g, where or repo, cfg=cfg)

    got = BS.baseline_for(
        repo, sha, command, lambda: measure_on(repo, sha, gdef, run),
        keep_days=int(cfg.baseline.keep),
    )  # fmt: skip
    return 0 if got.complete else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
