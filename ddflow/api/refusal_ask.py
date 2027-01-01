"""Ask a lane that ends about the refusals no record of its run names (RP-refusals-asked-at-the-end).

Shown after the answer of the commands in `refusal_notes.ENDINGS`, by the command line (`surfaces.cli_parser`) and
the MCP server (`surfaces.mcp._refusals`), so for every harness. It only asks: the answer and the
exit code are settled before, and an ask that cannot be built is left out."""

from __future__ import annotations

import re
import shlex
from dataclasses import replace
from itertools import takewhile
from pathlib import Path
from typing import Any

from ..config import Config
from ..core.model import State, fold
from ..infra.store import Store
from ..services import identity as ID
from ..services import refusals_open as RO
from ..services import report as R
from ..services import report_closing as RC
from ..services import searchcore as SC
from ..services import similar as SIM

#: The most refusals that are written out.
SHOWN = 5
_CUT = 160
#: A bug that scores less against a refusal is not offered: below the floor of `similar`, which
#: compares two texts written to describe a fault, not a command and its answer.
FLOOR = 0.25
_WORD = re.compile(r"[a-z][a-z_-]*")

_HEAD = (
    "ddflow: {n} refusal(s) or draft(s) of this run are settled by no record of yours. Settle each "
    "before you end; the closing report lists what stays open."
)
_NOTE = "  {me} session note --text '{rid}: <why the refusal was right>'"
_TAIL = (
    "Was a refusal right (a rule you ran into, no defect)? Then say why instead:\n{note}\n"
    "Over MCP: ddflow_bug action=found with the id in `summary` and relation=duplicate_of:ID (or "
    "new), or ddflow_session action=note with the id and the reason in `text`."
)


def _last_item(events: list[Any], who: str) -> str:
    held = (e for e in reversed(events) if e.kind == "lease.acquired")
    return next((e.subject for e in held if e.data.get("holder") == who), "")


def _likeliest(
    repo: Path, log: Any, cfg: Any, st: State, rows: list[RO.Refused]
) -> dict[str, tuple[str, float]]:
    """refusal id -> (the open bug that reads most like it, how alike), by the search that `bug
    found` uses. A reason of a few words tells little, so there the project's own floor holds."""
    store, out = Store(repo, cfg), {}
    store.ensure(log)
    with SC.matcher(store) as matcher:
        for r in rows:
            few = len(r.reason.split()) < RO.WORDS and not (r.guarded or r.draft)
            floor = cfg.dedupe.show_floor if few else FLOOR
            dedupe = replace(cfg.dedupe, on_match="ask", kinds=["bug"], show_floor=floor)
            about = (
                r.command
                if r.guarded or r.draft
                else f"{_words(r.command)} was refused: {r.reason}"
            )
            record = {"kind": "bug", "title": about, "body": ""}
            found = SIM.assess(matcher, record, replace(cfg, dedupe=dedupe))
            bugs = ((c.id, c.score) for c in found.candidates if c.kind == "bug")
            open_ones = (b for b in bugs if b[0] in st.bugs and st.bugs[b[0]].open)
            out[r.id] = next(open_ones, ("", 0.0))
    return out


def _words(command: str) -> str:
    """The first plain words of a command, for the search only."""
    return " ".join(takewhile(_WORD.fullmatch, command.split()[:3]))


def _verb(command: str) -> str:
    """The command without a word that may be an argument: one can name a host or a path, and what is
    filed goes into the log, which is pushed (operator, Q968ec1985e)."""
    plain = [w if _WORD.fullmatch(w) else "" for w in (*command.split()[:2], "", "")]
    if not plain[0]:
        return "a command"
    return " ".join(plain[:2]).strip() if plain[0] == "ddflow" else plain[0]


def _one(r: RO.Refused, bug: str, alike: float, st: State, me: str) -> str:
    often = f" ({r.times} times)" if r.times > 1 else ""
    text = f"`{r.command[:_CUT]}`{often}: {r.reason[:_CUT]}".rstrip(": ")
    if bug:
        title = " ".join((st.bugs[bug].title or st.bugs[bug].summary).split())[:_CUT]
        likely, answer = (
            f"likeliest open bug ({alike:.2f} alike): {bug} {title}",
            f"--duplicate-of {bug}",
        )
    else:
        likely, answer = "no open bug reads like it", "--new"
    why = r.reason.strip(" :")[:_CUT]
    said = r.command if r.draft else f"{_verb(r.command)} was refused: {why}"
    summary = shlex.quote(f"{r.id}: {said}")
    text = f"{'a bug you drafted and not filed: ' if r.draft else ''}{text}"
    return f"- {r.id} {text}\n  {likely}\n  {me} bug found {answer} --summary {summary}"


def ask(repo: Path, agent: str = "") -> str:
    """The ask for ``agent`` ("" = resolve who this process is), "" when nothing is open. The log is
    folded and searched only when something is. `refusal_notes.at_the_end` guards it."""
    cfg = Config.load(repo)
    log, who = ID.open_log(repo, cfg, agent, bind_cfg=True)
    events = log.read_all()
    item = _last_item(events, who.id)
    if not item:
        return ""
    rows, _unknown = RC.refused(repo, events, "", R.run_of(events, item, who.id))
    still = [r for r in rows if not r.settled]
    if not still:
        return ""
    st = fold(events, strict=False)
    me, shown = f"ddflow --agent {shlex.quote(who.id)}", still[:SHOWN]
    bugs = _likeliest(repo, log, cfg, st, shown)
    lines = [_HEAD.format(n=len(still)), *(_one(r, *bugs[r.id], st, me) for r in shown)]
    if len(still) > SHOWN:
        lines.append(f"and {len(still) - SHOWN} more: `ddflow report {item}` lists them")
    return "\n".join([*lines, _TAIL.format(note=_NOTE.format(me=me, rid=shown[0].id))])
