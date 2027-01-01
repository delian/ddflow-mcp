"""`approvals relay` (AP-relay-batch): the control agent's one call per round.

Attest what the person answered, withdraw or expire what became moot, then print every request that
still waits, in AskUserQuestion dialogs of at most four questions. It never answers or approves: the
attest step reads the harness-written transcript exactly as `approvals attest --all` does.

Ports and adapters: no new port. Who still runs or waits is read here, through the modules that own
it (the lane registry, the wait register, the declared harnesses, the process table in
`adapters.procscan`); `services.approvals.relay` is a function of what it is given."""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from itertools import pairwise
from pathlib import Path

from ..adapters import procscan
from ..adapters.clock import DEFAULT as CLOCK
from ..config import Config
from ..core import outcome as O
from ..core.handlers.asks import APPROVAL
from ..core.model import State, fold
from ..infra import harness_identity as HID
from ..services import waits as WT
from ..services.approvals import hints as HI
from ..services.approvals import relay as RL
from ..services.approvals import view as V
from ..services.lanes import registry as REG
from . import approvals_harness as AH
from . import controllers as CA
from ._base import _load

#: An option of the python interpreter; `-W` and `-X` may have their value in the next word.
_INTERPRETER = re.compile(r"-[bBdEiIOPqRsSuvx]+|-[WX].*")


def _attest_step(repo: Path, agent: str) -> tuple[list[str], list[dict[str, str]], list[str]]:
    """Attest every answered request: (attested ids, refusals, text lines)."""
    got = AH.approvals_attest_all(repo, agent=agent)
    ids = got.data.get("id") or []
    attested = [ids] if isinstance(ids, str) else list(ids)
    text = [str(got.data["text"])] if got.data.get("text") else []
    return attested, list(got.data.get("refused") or []), text


def _live(repo: Path, cfg: Config, st: State) -> tuple[set[str], set[str] | None]:
    """(the lanes that run, every agent that may still run). A lane runs when it holds a live
    lease or its lane record is live; an agent may also run because its harness declared it or a
    `ddflow wait` of it goes on. The second is None when one of these cannot be read: then nobody is
    known to be gone."""
    now = CLOCK.wall()
    lanes = {
        it.lease.holder
        for it in st.items.values()
        if it.lease is not None and it.lease.live(now, cfg.lease.grace_s)
    }
    entries, whole = REG.entries_checked(repo)
    lanes |= {name for e in entries if REG.live(e, now) for name in (e.lane, e.holder) if name}
    declared = HID.running(repo)
    waits, every = WT.live_waiters_checked(repo, now)
    if declared is None or not (whole and every):
        return lanes, None
    return lanes, lanes | declared | {w.agent for w in waits}


def _is_ddflow(argv: Sequence[str]) -> bool:
    """Whether the program that ``argv`` runs is ddflow: its script, or its module, with or without
    the interpreter and that one's own options."""
    words = list(argv)
    if Path(words[0]).name.startswith("python"):
        words = words[1:]
        while words and _INTERPRETER.fullmatch(words[0]):
            words = words[2 if words[0] in ("-W", "-X") else 1 :]
        words = words[1:] if words[:1] == ["-m"] else words
    return bool(words) and Path(words[0]).name == "ddflow"


def _awaited(ids: Collection[str]) -> set[str]:
    """Those of ``ids`` that a process here waits for (`ddflow wait --approval ID`): it is in no
    register, and its lane often gave its lease back."""
    named: set[str] = set()
    for argv in (p.argv for p in procscan.snapshot()):
        if "wait" not in argv or not _is_ddflow(argv):
            continue
        begin = argv.index("wait")
        for option, value in pairwise((*argv[begin:], "")):
            name, _, joined = option.partition("=")
            if name == "--approval":
                named.add(joined or value)
    return named.intersection(ids)


def _held_back(
    hold: Sequence[str], waiting: dict[str, dict]
) -> tuple[dict[str, str], list[str], str]:
    """``--hold ID=REASON``: (id -> reason of what waits, what to say of the others, why it is
    refused). The person reads the reason, so there is none without one."""
    held, notes = {}, []
    for given in hold:
        ask_id, _, why = (x.strip() for x in given.partition("="))
        if not ask_id or not why:
            return {}, [], f"--hold takes ID=REASON, not {given!r}: the person is shown the reason"
        row = waiting.get(ask_id)
        if row is None:
            notes.append(f"{ask_id}: nothing to hold back, it does not wait for a person")
        elif row["type"] != APPROVAL:
            return (
                {},
                [],
                f"--hold is for approvals, and {ask_id} is a question: it is always shown",
            )
        else:
            held[ask_id] = f"held back: {why}"
    return held, notes, ""


def _dialogs_text(dialogs: list[dict]) -> str:
    """The dialogs, each with its number, and how they follow each other."""
    many = len(dialogs)
    return (
        "When the person has written 'ask me' (operator, Q51b2c9bce6 and Qcd6bd52d32), open the "
        "dialogs below one after the other, without waiting for another word; stop when the person "
        "dismisses one. `ddflow approvals relay --attest` may run in the background meanwhile; do "
        "not open again what was already shown in this round.\n"
        + "\n".join(f"dialog {n} of {many}:\n{RL.printed(d)}" for n, d in enumerate(dialogs, 1))
    )


def _batch_text(data: dict, lines: list[str]) -> str:
    """What the control agent is told: the notes, the AskUserQuestion dialogs, and every request
    that is not in one, with why (the size bound, typed T3, a user-run session, held back)."""
    out = list(lines)
    if data["ids"]:
        dialogs = data.get("dialogs") or [{"ids": data["ids"], "input": data["input"]}]
        shown = [i for d in dialogs for i in d["ids"]]
        out.append(
            "Post these requests to the person now, in a plain message, unaltered (each question "
            "carries its request id and digest), and keep working. "
            + HI.WHILE_OPEN.format(id="ID")
            + f" ID is each of {', '.join(shown)}."
            + " Each dialog is an input of AskUserQuestion: put it there only when nothing else is left to do and your driver delta says ddflow reads its answers. Where "
            "ddflow reads no chat answer, the person runs `ddflow approvals approve ID --digest DIGEST` "
            "(or `deny`; for a question `ddflow approvals answer ID --text ANSWER`) in their own "
            "terminal. After answers in the chat run `ddflow approvals relay --attest` "
            "(it attests "
            "each answered one, tidies, and prints what still waits). " + _dialogs_text(dialogs)
        )
    if beyond := data.get("beyond"):
        out.append(
            f"{len(beyond)} more wait and did not fit into one answer; run this again "
            "after the answers:"
        )
        out += [f"{b['id']} ({b['agent']}): {b['text']}" for b in beyond]
    if lost := data.get("unanswered"):
        out.append(
            "These questions ended unanswered and were not filed again; tell the person, and have "
            "the asker file each that still matters:"
        )
        out += [f"{u['id']} ({u['agent']}): {u['text']}" for u in lost]
    out += [f"{t['id']}: {t['say']}" for t in data["typed"]]
    out += [f"{u['id']}: {u['why']}" for u in data["skipped"]]
    return "\n".join(out)


def _result(data: dict, lines: list[str]) -> O.Outcome:
    shown = _batch_text(data, lines)
    if data["refused"]:
        why = "; ".join(f"{r['id']}: {r['reason']}" for r in data["refused"])
        reason = f"{len(data['attested'])} attested; {len(data['refused'])} refused -- {why}"
        return O.refused("approvals.relay", f"{reason}\n{shown}", **data, text=shown)
    waits = data["ids"] or data["typed"] or data["skipped"] or data["unanswered"]
    if waits or data["attested"] or data["withdrawn"]:
        return O.ok("approvals.relay", **data, text=shown or "nothing is waiting for a person")
    return O.nothing("approvals.relay", "nothing is waiting for a person", **data)


def _laid_out(
    log, cfg: Config, limit: int, held: dict[str, str], lanes: set[str]
) -> tuple[dict, list[dict[str, str]]]:
    """(the dialogs and lists of what waits now, what is in no dialog with why)."""
    state = fold(log.read_all(), strict=False)
    waiting = V.waiting_for_a_person(state)
    theirs = CA.users_own(cfg, log, {r["requested_by"] for r in waiting})
    skip = {
        r["id"]: held.get(r["id"]) or f"a user-run session ({theirs[r['requested_by']]}) answers it"
        for r in waiting
        if r["id"] in held or r["requested_by"] in theirs
    }
    out = RL.batch(state, cfg, limit=limit, skip=skip, lanes=lanes)
    return out, [{"id": i, "why": why} for i, why in skip.items()] + out["unsupported"]


def approvals_relay(
    repo: Path,
    *,
    attest: bool = False,
    limit: int = RL.MAX_QUESTIONS,
    hold: Sequence[str] = (),
    agent: str = "",
) -> O.Outcome:
    """Tidy, then lay out what still waits for a person. ``attest`` first records the answered;
    ``hold`` (``ID=REASON``) leaves an approval out of this call and out of the tidy."""
    if not 1 <= limit <= RL.MAX_QUESTIONS:
        return O.refused(
            "approvals.relay", f"--limit is 1 to {RL.MAX_QUESTIONS} (the question tool's own cap)"
        )
    log, cfg, st = _load(repo, agent)
    if not cfg.approvals.accept_harness:
        return O.refused(
            "approvals.relay", "the harness channel is off ([approvals].accept_harness)"
        )
    held, unheld, wrong = _held_back(hold, {r["id"]: r for r in V.waiting_for_a_person(st)})
    if wrong:
        return O.refused("approvals.relay", wrong)
    attested, refused, notes = _attest_step(repo, agent) if attest else ([], [], [])
    lanes, living = _live(repo, cfg, st)
    if living is None:
        unheld.append("cannot tell which lanes still run: no request was closed because of its age")
    spare = {*held, *(r["id"] for r in refused)}
    spare |= _awaited([r["id"] for r in V.waiting_for_a_person(st)])
    withdrawn = RL.tidy(log, cfg, by=agent or log.agent_id or "relay", live=living, spare=spare)
    out, skipped = _laid_out(log, cfg, limit, held, lanes)
    known = {u["id"] for u in out["unsupported"]}  # reported as skipped, not as a refusal
    refused = [r for r in refused if r["id"] not in known]
    data = {
        **out,
        "attested": attested,
        "refused": refused,
        "withdrawn": withdrawn,
        "skipped": skipped,
    }
    return _result(
        data, [*notes, *unheld, *[f"{w['id']} {w['kind']}: {w['reason']}" for w in withdrawn]]
    )
