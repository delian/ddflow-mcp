"""`approvals question`: an agent asks the operator an open question (HYB-question-relay), and what
happens to the asker once a person has answered. Nothing here answers: an answer is a person's act
(`approvals answer`) or the harness transcript's (`approvals attest`)."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..core import outcome as O
from ..services import attention_asks as AT
from ..services import question_route as QR
from ..services.approvals import question as Q
from ..services.lanes import registry as REG
from ..services.logview import log_view
from ._base import _load
from .ask_wake import ring

KIND = "approvals.question"


def _own_item(st, cfg, agent: str) -> str:
    """The one item ``agent`` holds a live lease on, or ""."""
    return QR.own_item(st, cfg, agent)


def read_command(ask_id: str, wait_s: int = 0) -> str:
    """The wait that reads the answer; ``wait_s`` (``agent.ask_wait_s``) bounds one call so the
    harness's shell limit does not kill it."""
    return f"ddflow wait --approval {ask_id}" + (f" --timeout {wait_s}" if wait_s else "")


def park_advice(ask_id: str, item: str, wait_s: int = 0) -> str:
    """What an asker does when nobody answers: park with the question on record, then end."""
    if not item:
        return (
            f"if nobody answers, record it (`ddflow session note`, naming {ask_id}) and end; "
            "never guess the answer"
        )
    return (
        f"if nobody answers, park and end, never guess: `ddflow pause {shlex.quote(item)} --note "
        f"'waits for the operator: question {ask_id}' --next '{read_command(ask_id, wait_s)}'`"
    )


@log_view()  # one load: the ask filed here is applied to it
def approvals_question(
    repo: Path,
    text: str,
    *,
    options: list[str] | None = None,
    item: str = "",
    key: str = "",
    recommend: str = "",
    why: str = "",
    reason: str = "",
    agent: str = "",
) -> O.Outcome:
    """File ``text`` for the operator and return its id at once; `wait --approval ID` then
    returns the answer. The same question again returns the same id."""
    log, cfg, st = _load(repo, agent)
    me = log.agent_id
    options, marked = Q.split_recommended(options or [])  # "(Recommended)" on an option
    recommend = recommend or marked
    why = (
        why or reason
    )  # the MCP face has no `why`: its `reason` is it (refused without a recommendation)
    if item and item not in st.items:
        return O.failed(KIND, f"no item {item}")
    item = item or _own_item(st, cfg, me)
    try:
        got = Q.file(
            log, cfg, agent=me, text=text, options=options, item=item, key=key,
            recommend=recommend, why=why, now=CLOCK.wall(),
        )  # fmt: skip
    except Q.AskRefused as exc:
        return O.refused(KIND, str(exc))
    if got.new:  # after `Q.file`, so outside its append lock: this writes inboxes
        AT.announce(log, cfg, got.id)
    word = "filed" if got.new else f"was already asked ({got.state})"
    if got.delivered:  # used once already: read it, it is not handed over again
        show = f"ddflow approvals show {got.id}"
        text = f"question {got.id} was already asked and its answer handed over: `{show}` shows it"
        return O.ok(KIND, id=got.id, new=False, item=item, next=show, text=text)
    return O.ok(
        KIND,
        id=got.id,
        new=got.new,
        item=item,
        next=read_command(got.id, cfg.agent.ask_wait_s),
        text=f"question {got.id} {word}: a person answers it, never an agent. Its answer comes "
        f"from `{read_command(got.id, cfg.agent.ask_wait_s)}`; {park_advice(got.id, item, cfg.agent.ask_wait_s)}",
    )


def lane_entry(repo: Path, agent: str) -> REG.Entry | None:
    """The supervised lane whose worker identity is ``agent``, or None."""
    e = REG.read(repo, agent)
    return e if e is not None and e.holder in ("", agent) else None


def resume_call(repo: Path, row: dict[str, Any]) -> str:
    """Who continues the asker of an answered question, and with which command."""
    ask_id, asker = row["id"], row["requested_by"]
    e = lane_entry(repo, asker)
    if e is None:
        item = Q.record_of(row).get("item")
        other = f", or whoever claims {item}," if item else ""
        return (
            f"{asker}{other} reads it with `{read_command(ask_id)}`; if {asker} has stopped, "
            "the session that started it resumes it under the same identity"
        )
    if REG.live(e, CLOCK.wall()):
        return f"{asker} is running and reads it with `{read_command(ask_id)}`"
    what = "question" if row["type"] == "question" else "approval request"
    task = f"The operator answered {what} {ask_id}: run `{read_command(ask_id)}`, then continue."
    return (
        f"lane {asker} has ended: its controller ({e.master or 'the session that started it'}) or "
        f"you resume it with `ddflow spawn resume {shlex.quote(e.lane)} --task {shlex.quote(task)}`"
    )


def answered(repo: Path, cfg, row: dict[str, Any]) -> str:
    """After a person answered ``row``: wake the asker (`ask_wake.ring`: a message without the
    answer, a resume for an ended lane) and say who carries on."""
    return "\n".join([*ring(repo), f"Next: {resume_call(repo, row)}"])
