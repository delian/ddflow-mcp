"""`ddflow session redact EVENT`: who may take a text out of a recorded event, and what is left.

`sessions.session_redact` rewrites the event in place, and only while git holds no copy. A person
does it at once. An agent asks the operator: the record is of what they said, or of what agents
did, and a rewrite leaves no trace of the old text but a note that there was one.

What is asked carries the event, its kind and the field, never the text, which may be the secret.

Ports and adapters: composes the approval service and `sessions.session_redact`; no new port.
"""

from __future__ import annotations

from pathlib import Path

from ...core import outcome as O
from ...services import identity as ID
from ...services.approvals import consume as CN
from ...services.approvals.canon import Canon, content_digest
from .._base import _load
from .sessions import _check_uncommitted_shards, _event_shards, session_redact

VERB = "session.redact"
#: Said after a redaction: the copies of the text ddflow did not write, or keeps on this machine.
REMAINS = (
    "Not touched: this machine's command log (.ddflow/local/cmdlog.jsonl), if the text was typed in "
    "a command, and the coding agent's own transcript. If it was a secret, rotate it."
)


def redact_recorded(
    repo: Path,
    event_id: str,
    *,
    field: str = "text",
    reason: str = "",
    approval: str = "",
    agent: str = "",
) -> O.Outcome:
    """Redact ``field`` of an event that is not committed yet; an agent spends an approval."""
    if ID.agent_marker(agent):
        refused = _asked(Path(repo), event_id, field, reason, approval, agent)
        if refused is not None:
            return refused
    out = session_redact(repo, event_id, field=field, reason=reason, agent=agent)
    return O.ok(VERB, **out.data, remains=REMAINS) if out.exit == O.OK else out


def _asked(
    repo: Path, event_id: str, field: str, reason: str, approval: str, agent: str
) -> O.Outcome | None:
    """The refusal of an agent without the operator's approval of exactly this redaction, or None.
    What could never be redacted is refused first, so that nobody is asked for it."""
    log, cfg, _st = _load(repo, agent)
    event = log._find_event(event_id)
    if event is None or field not in event.data:
        return None  # `session_redact` says which
    shards = _event_shards(log, event_id)
    held = _check_uncommitted_shards(log.root, shards, event_id, with_history=True)
    if held is not None:
        return held
    canon = Canon(
        verb=VERB,
        agent=log.agent_id,
        item=event_id,
        target=field,
        args={"kind": event.kind, "session": event.subject},
        state=content_digest(f"{event_id}:{field}"),
    )
    decided = CN.operator_gate(log, cfg, canon, approval_id=approval, reason=reason, auto=False)
    return None if decided.ok else O.refused(VERB, decided.message, id=event_id)
