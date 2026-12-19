"""`pins regenerate --all`: the stale set one approval names, and each re-recording's diff
(AA-pins-regenerate-all).

Ports and adapters: the application layer. Git is reached only through `adapters.git` (`G.run`),
the recipes and digests through `services.pins` / `services.pins_written`, and the approval
state through `services.approvals.class_states`; nothing here opens a process or file itself."""

from __future__ import annotations

from pathlib import Path

from ..adapters import git as G
from ..core import outcome as O
from ..services import pins as PN
from ..services import pins_written as PW
from ..services.approvals import class_states as APCS


def stale_set(repo: Path, cfg, on_progress, outcome) -> dict[str, str] | O.Outcome:
    """``{stale pin: digest of its files as recorded}`` in re-recording order, the set an `--all`
    approval binds; an Outcome when nothing is stale or the pins could not be judged."""
    found = PN.regenerate(repo, cfg, check=True, on_progress=on_progress)
    if found.problem:
        return O.failed("pins", found.problem)
    if found.failed or found.unavailable:
        return outcome(found, True)
    files = {r.name: r.files for r in PN.load_recipes(repo, cfg)}
    names = [p.name for p in found.pins if p.stale]  # PN.regenerate reports in re-record order
    if not names:
        return O.nothing("pins", "no pin is stale: nothing to re-record, no request filed")
    return {n: APCS.pins_state(PW.snapshot(repo, files[n]))[:12] for n in names}


_NUMSTAT_TABS = 2  # `added<TAB>removed<TAB>path`


def attach_diffs(repo: Path, cfg, out: O.Outcome) -> None:
    """Put each re-recorded pin's change on its row: ``N file(s) +added/-removed`` (git numstat)."""
    for row in out.data.get("pins", []):
        if not (isinstance(row, dict) and row.get("regenerated")):
            continue
        num = G.run(repo, "diff", "--numstat", "--", *row["files"])
        lines = [ln.split("\t") for ln in num.out.splitlines() if ln.count("\t") == _NUMSTAT_TABS]
        add = sum(int(a) for a, _, _ in lines if a.isdigit())
        rem = sum(int(r) for _, r, _ in lines if r.isdigit())
        new = G.run(repo, "ls-files", "--others", "--exclude-standard", "--", *row["files"])
        fresh = len([ln for ln in new.out.splitlines() if ln.strip()])
        row["diff"] = f"{len(lines)} file(s) +{add}/-{rem}" + (f", {fresh} new" if fresh else "")


def listing(listed: dict[str, str]) -> str:
    """Each stale pin with its recorded-before digest, in re-recording order: what the person
    reads in the request and what the digest binds."""
    return ", ".join(f"{n}:{d}" for n, d in listed.items())
