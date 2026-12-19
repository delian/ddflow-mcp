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


def stale_set(repo: Path, cfg, on_progress, outcome, scope=True) -> dict[str, str] | O.Outcome:
    """``{stale pin: digest of its files as recorded}`` in re-recording order, the set an `--all`
    approval binds; an Outcome when nothing is stale or the pins could not be judged."""
    subset = scope if isinstance(scope, tuple) else ()  # `--only a,b`: just these pins
    known = PN.load_recipes(repo, cfg)
    if unknown := [n for n in subset if n not in {r.name for r in known}]:
        return O.failed("pins", f"no pin named {unknown[0]!r} in {cfg.pins.recipes_file}")
    chosen = [r for r in known if not subset or r.name in subset]
    found = PN.regenerate(repo, cfg, check=True, on_progress=on_progress, recipes=chosen)
    if found.problem:
        return O.failed("pins", found.problem)
    if found.failed or found.unavailable:
        return outcome(found, True)
    files = {r.name: r.files for r in PN.load_recipes(repo, cfg)}
    names = [p.name for p in found.pins if p.stale]  # PN.regenerate reports in re-record order
    if not names:
        return O.nothing("pins", "no pin is stale: nothing to re-record, no request filed")
    return {n: APCS.pins_state(PW.snapshot(repo, files[n]))[:12] for n in names}


def scope(only: str, all_pins, verb: str):
    """``(only, all_pins)`` of a call: `--all` is every stale pin (a bool), `--only a,b` a subset
    (a tuple of names, one request); `--all` with `--only` is an Outcome refusal."""
    if all_pins and only:
        return O.failed("pins", "--all and --only are exclusive: --all is every stale pin"), 0
    if "," in only and verb == "regenerate":
        return "", tuple(n for n in only.split(",") if n) or True
    return only, all_pins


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
