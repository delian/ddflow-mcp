"""A blocked item's dependency report must say WHO works a dep, not only the dep's state.

`dep_status()` returned ``f"{dep} is {it.state}"`` and never said whether that dep holds
a live lease (and by whom) or is RUNNING with no live lease (`interrupted`). From a
dependent's view a dep a lane is actively working and a dep whose lease expired both
rendered identically as "X is running", so a lane started on the dependent could not tell
"just wait, someone is working the dep" from "nobody is working the dep, I must start it
first" — and would sit forever on a requirement nobody was going to fulfil (Bc19d52bc58).

The three states a driver must be able to tell apart from `next --blocked`:

* **leased** — a live lane holds it: name the holder.
* **running, no live lease** — interrupted: nobody is working it.
* **open** — never claimed: no one has it.

Each is asserted against the blocked item's `detail`, the exact text an agent reads.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.infra.log import EventLog


def _project(repo: Path) -> None:
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P1", "--title", "P1", "--globs", "src/**")
    run_cli(repo, "task", "add", "T1", "--phase", "P1", "--title", "dep", "--globs", "src/t1.py")
    run_cli(
        repo,
        "task",
        "add",
        "T2",
        "--phase",
        "P1",
        "--title",
        "dependent",
        "--globs",
        "src/t2.py",
        "--needs",
        "T1",
    )


def _blocked(repo: Path) -> dict:
    code, out, err = run_cli(repo, "--json", "next")
    assert code in (0, 2), f"exit {code}\n{out}\n{err}"
    return {b["item"]: b for b in json.loads(out)["blocked"]}


def test_a_blocked_items_detail_names_the_holder_when_the_dep_is_leased(repo):
    _project(repo)
    run_cli(repo, "claim", "T1", agent="lane-A")
    b = _blocked(repo)["T2"]
    assert b["reason"] == "deps", b
    assert "leased by lane-A" in b["detail"], (
        f"a dep a live lane holds must name the holder, not just 'is running': {b}"
    )


def test_a_blocked_items_detail_says_interrupted_when_the_dep_runs_with_no_lease(repo):
    _project(repo)
    log = EventLog(repo, "seed")
    log.append("item.started", "T1", {})  # RUNNING, nobody holds it
    b = _blocked(repo)["T2"]
    assert "no live lease" in b["detail"] and "interrupted" in b["detail"], (
        f"a dep that is RUNNING with no live lease must say nobody is working it, "
        f"never the ambiguous 'is running': {b}"
    )
    assert b["detail"].rstrip(".)") != "T1 is running", f"ambiguous wording unchanged: {b}"


def test_a_blocked_items_detail_says_open_when_the_dep_is_unclaimed(repo):
    _project(repo)
    b = _blocked(repo)["T2"]
    assert "open (unclaimed)" in b["detail"], (
        f"an open dep nobody claimed must say so, not just 'is open': {b}"
    )


def test_show_names_the_item_unmet_dependencies(repo):
    """`ddflow show` must not be blocker-blind (cf Bc4fef29fa0): it names the unmet dep
    and, through the same wording, whether that dep is leased/interrupted/open."""
    _project(repo)
    run_cli(repo, "claim", "T1", agent="lane-A")
    code, out, err = run_cli(repo, "--json", "show", "T2")
    assert code == 0, f"exit {code}\n{out}\n{err}"
    shown = json.loads(out)
    text = json.dumps(shown)
    assert "T1" in text and "leased by lane-A" in text, (
        f"show must surface the blocker with its holder: {shown}"
    )
