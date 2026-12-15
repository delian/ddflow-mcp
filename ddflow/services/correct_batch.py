"""One approval for a correction of MANY records (bug Bd8af49e843).

`ddflow correct` on a list of records files ONE request on the ask engine: its question lists
every record with the value it holds now and the value it would get, and it carries as many
uses as it lists records. A person answers it once; each record then corrected spends one use.
The question never shows a part of the list: a batch is bounded, so the question is.

What the person read is what may be written. The request keeps, in its canonical record, the
list as it was when it was filed: per record the kind, the field and the value it held. At use
the state is read AGAIN under the log lock, and a record whose value is no longer the one the
question showed is skipped and named, never corrected: nobody approved its new state.

Nothing here answers an ask: an agent files and spends, a person approves (the engine's rule).

Ports and adapters. This is the service layer; it adds no port and no adapter. It reuses the
event log port (`log`: `read_all`, `append`, `decide_then_append`; the fakes and a temporary
repository serve it in tests), the ask engine (`services/ask/engine`: `request`, the one writer
of `ask.requested`), the approvals service (`approvals/request` renders and quotes the question,
`approvals/consume` judges an answer and names the route) and the clock (`core.clock`, read
under the lock). The API above it (`api/record_correct_batch`) validates and applies the one
permission rule; the surface (`surfaces/declared/record_correct`) parses the arguments and reads
a `--batch` file exactly as `--from-file` reads its text, so a remote MCP caller, who has no
file, passes `ids`. No network, no credential, nothing outside the repository.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from ..config import Config
from ..core import clock
from ..core import digest as D
from ..core.handlers.asks import asks_of
from . import attention_asks as AT
from .approvals import consume as CN
from .approvals import request as R
from .approvals.canon import Canon
from .ask import engine as E
from .logview import log_view, view_state

VERB = "record.correct"
#: The marker of a batch in a request's canonical record (`Canon.state` is this JSON).
MARK = "correct.batch@1"
#: The verb that lists a batch record by record with what each holds now.
LIST = "ddflow correct --approval {ask}"

#: (subject, event data) of one correction, and why a record was left alone.
Effect = tuple[str, dict[str, Any]]
Plan = Callable[[Any, dict[str, Any]], Sequence[Effect]]


@dataclass(frozen=True)
class Row:
    """One record of a batch as the question shows it."""

    kind: str
    id: str
    #: The record's own name of the field (a generic `body` is a bug's `summary`).
    name: str
    #: The value it held when the request was filed, as text (`held`: whole when short, else
    #: its head and a digest, so a request stays small whatever the field holds).
    old: str
    #: Where the requester says the new value comes from. Their words: shown quoted, untrusted.
    evidence: str = ""


@dataclass(frozen=True)
class Batch:
    field: str
    new: Any
    rows: tuple[Row, ...]
    #: The length up to which a row keeps its old value whole (`held`); kept with the request,
    #: so a later read is compared the way the request recorded it whatever the config says then.
    clip: int = 0

    def state(self) -> str:
        """The canonical text the request binds: the field, the new value and every row."""
        rows = sorted([r.kind, r.id, r.name, r.old, r.evidence] for r in self.rows)
        return json.dumps(
            {"v": MARK, "field": self.field, "new": self.new, "clip": self.clip, "rows": rows},
            sort_keys=True,
            separators=(",", ":"),
        )

    def by_id(self) -> dict[str, Row]:
        return {r.id: r for r in self.rows}


def whole(value: Any) -> str:
    """A field's value as text, WHOLE: the string itself, or the canonical JSON of anything
    else. Never clipped or quoted: this is what two values are compared by. (What a question
    displays is `request.untrusted` of it; what a request keeps of an old value is `held`.)"""
    return value if isinstance(value, str) else D.canonical(value)


def held(value: Any, clip: int) -> str:
    """What a request keeps of the value a record holds: the text itself up to ``clip``
    characters, else its head, its length and a digest. Two reads are the same value exactly
    when this is the same, and a batch of long texts does not become a request of that size."""
    text = whole(value)
    if clip <= 0 or len(text) <= clip:
        return text
    return f"{text[:clip]} (+{len(text) - clip} more characters, digest {D.content_digest(text)})"


def canon_of(agent: str, batch: Batch, reason: str) -> Canon:
    state = batch.state()
    return Canon(
        verb=VERB,
        agent=agent,
        item=f"batch:{D.content_digest(state)[:12]}",
        target=batch.field,
        args={"reason": reason, "records": str(len(batch.rows))},
        state=state,
    )


def stored(row: dict[str, Any] | None) -> Batch | None:
    """The batch a request was filed for, or None when ``row`` is not a batch request."""
    if not row or row.get("verb") != VERB:
        return None
    try:
        state = json.loads(json.loads(row.get("canon") or "{}").get("state") or "null")
    except ValueError:
        return None
    if not isinstance(state, dict) or state.get("v") != MARK:
        return None
    try:
        rows = tuple(Row(*(str(c) for c in r)) for r in state["rows"])
        return Batch(str(state["field"]), state["new"], rows, int(state.get("clip", 0)))
    except (KeyError, TypeError, ValueError):
        return None


def lines(batch: Batch, *, limit: int, ask_id: str) -> list[str]:
    """What the question says of the batch: the count, the new value, and EVERY record with the
    value it holds. Nothing is left out or counted instead of shown: the person approves what
    they read, so the bound on a question is the bound on a batch (`[records].correct_batch_max`).
    Records that hold the same value on the same evidence share one line, which keeps a long
    list of one mistake short. Every value is one quoted, control-free, clipped line
    (`request.untrusted`); a record's kind and id come from the state and are flattened too."""
    n = len(batch.rows)
    out = [
        f"  batch   : {n} record(s), field {batch.field}, every one listed below; one use "
        "corrects ONE record, and a record that changed since this request is skipped and "
        f"named, never corrected (`{LIST.format(ask=ask_id)}` lists each with its state)",
        f"  new     : {R.untrusted(whole(batch.new), limit)}",
    ]
    groups: dict[tuple[str, str], list[str]] = {}
    for r in sorted(batch.rows, key=lambda r: (r.kind, r.id)):
        groups.setdefault((r.old, r.evidence.strip()), []).append(f"{r.kind} {r.id}")
    for (old, evidence), names in groups.items():
        out.append(f"    was {R.untrusted(old, limit)} [{len(names)}]: {', '.join(names)}")
        if evidence:
            out.append(f"      evidence (requester's, untrusted): {R.untrusted(evidence, limit)}")
    return out


def file(log, cfg: Config, state, agent: str, batch: Batch, reason: str) -> R.Filed:
    """Request ONE approval for ``batch`` (or return the identical request still waiting)."""
    canon = canon_of(agent, batch, reason)
    if (row := R.pending_for(state, canon)) is not None:
        return R.Filed(row["id"], False, canon.digest())
    ask_id = E.new_ask_id()
    uses = len(batch.rows)
    site = canon.site
    asked = E.request(
        log,
        cfg,
        ask_id=ask_id,
        subject=canon.subject(),
        text=R.render(
            canon,
            reason,
            cfg.approvals.reason_chars,
            uses=uses,
            ask_id=ask_id,
            evidence=lines(batch, limit=cfg.approvals.reason_chars, ask_id=ask_id),
        ),
        digest=canon.digest(),
        command=E.Command(
            verb=VERB,
            tier=site.tier,
            min_level=site.min_level,
            uses=uses,
            use_ttl_s=cfg.approvals.use_ttl_s,
            canon=canon.json(),
        ),
    )
    AT.announce(log, cfg, asked.id)
    return R.Filed(asked.id, True, canon.digest())


def route(log, cfg: Config, filed: R.Filed, agent: str, batch: Batch, reason: str) -> str:
    """How the request gets answered, in the words every other gated command uses."""
    return CN.route(
        filed.id,
        canon_of(agent, batch, reason),
        new=filed.new,
        chat=CN.H.chat_t3(cfg),
        repo=CN._route_repo(log),
    )


def spend_each(
    log, cfg: Config, canon: Canon, ask_id: str, plan: Plan, *, now: float | None = None
) -> tuple[CN.Decision, list[str], int]:
    """Judge ``ask_id`` against ``canon`` and write the corrections ``plan`` returns, one use
    spent per correction, all under the log lock. ``(decision, corrected ids, uses left)``.

    ``plan(state, stamp)`` is given the state the lock vouches for, so what it compares a
    record with is what the record holds at the moment of the write. No more corrections are
    written than the approval has uses left."""
    done: list[str] = []
    left = 0
    with log_view(), log.decide_then_append(lambda: view_state(log)) as state:
        at = clock.now_utc().timestamp() if now is None else now
        row = asks_of(state).get(ask_id)
        d = CN._judged(row, canon, ask_id, now=at, cfg=cfg)
        if d.ok:
            left = row["uses"] - row["used"]
            for subject, data in list(plan(state, d.stamp))[:left]:
                log.append("record.corrected", subject, data)
                log.append(
                    "ask.consumed",
                    ask_id,
                    {
                        "id": ask_id,
                        "by": canon.agent,
                        "verb": canon.verb,
                        "digest": d.stamp["digest"],
                        "effect": subject,
                    },
                )
                done.append(subject)
            left -= len(done)
    return d, done, left
