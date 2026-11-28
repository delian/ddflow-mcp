"""What the event log's redaction reads before it writes: the local reviewers' names and
model strings, and the values an event declares to be model ids. Split out of `_eventlog`
(rule r-small-files); `_eventlog.EventLog._redact_data` is the caller."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...adapters.http import local_endpoint as _is_local_endpoint
from .. import tomlcfg as TC


@dataclass
class _LocalReviewer:
    """The reviewer fields redaction cares about: name, model and local endpoint."""

    name: str = ""
    model: str = ""
    base_url: str = ""


def _reviewer_redact_names(root: Path, models: set[str] | None = None) -> list[str]:
    """The LOCAL configured reviewers' service names and model strings.

    A local reviewer's endpoint names a private address, so its service name and model
    are none of a secret, a host, a path or the machine's own name: the committed-log
    name pass must learn them or they leak into the pushed shards as review evidence
    (bug B8ef0d325ed). A public reviewer's name and model name a public endpoint and
    stay. Read with ``toilcfg`` (infra), never ``services.review``, so the log stays on
    its own layer; anything unreadable is the caller's fallback, not this write's.
    ``models`` collects the model strings among them (`_declared_model_ids` spares one
    only where an event declares it a model id; a service name is never spared).
    """
    try:  # anything failing to load is the caller's fallback, not this write's
        out: list[str] = []
        blocks = TC.overlay_array(
            TC.config_paths(root, "reviewers.toml"),
            "reviewer",
            _LocalReviewer,
            key="name",
            fallback_key="model",
            lenient=True,
            quiet=True,
        )
        for name, spec in blocks.items():
            where = spec if isinstance(spec, dict) else {}
            if not _is_local_endpoint(str(where.get("base_url") or "")):
                continue
            if name:
                out.append(name)
            model = str(where.get("model") or "")
            if model and model != name:
                out.append(model)
                if models is not None:
                    models.add(model)
        if models is not None:
            # A string that is ALSO some reviewer's service name is a name first: sparing it
            # as a model id would write that service name into the log.
            taken = {str(n).casefold() for n in blocks}
            models.difference_update({m for m in models if m.casefold() in taken})
        return out
    except Exception:
        return []


#: The field that holds the model a piece of work was written by. Reviewer independence is
#: judged against it, so it has to be the id itself.
_MODEL_FIELD = "author_model"
#: The events that record who wrote an item, in a field of that name: a completion, and the
#: pull request a PR-flow item is completed from (`services/flow/_sync` judges on it).
_AUTHOR_EVENTS = ("item.completed", "pr.opened")
#: Other events with a field that IS the model a lane runs on (a claim's, Be4a2b5a069).
_MODEL_EVENTS = {"lease.acquired": "model"}
#: Where a row of a batch correction request keeps the value its record held
#: (`services.correct_batch.Batch.state`: kind, id, field name, old value, evidence).
_ROW_OLD = 3


def _declared_model_ids(kind: str, data: dict[str, Any]) -> set[str]:
    """The values an event of ``kind`` DECLARES to be model ids (bug Bb3d708d706): the author
    model of a completion, of a correction of that field, and the old and new values of a
    batch correction request of that field (its canonical record, which the log keeps
    verbatim, is what the question's text is rendered from). A pull request's author model too.

    A model id is not a name. The name pass still learns the local reviewers' model strings
    (B8ef0d325ed: they must not leak as review evidence), so without this an author model
    equal to one was written as `[REDACTED:name]`, by a completion and by its correction
    alike. Nothing else is declared: a model string in any other field or event is text."""
    found: list[Any] = []
    if kind in _AUTHOR_EVENTS:
        found.append(data.get(_MODEL_FIELD))
    elif kind in _MODEL_EVENTS:
        found.append(data.get(_MODEL_EVENTS[kind]))
    elif kind == "record.corrected":
        fields = data.get("fields")
        found.append(fields.get(_MODEL_FIELD) if isinstance(fields, dict) else None)
    elif kind == "ask.requested" and data.get("canon"):
        try:
            canon = json.loads(data["canon"])
            if canon.get("verb") == "record.correct" and canon.get("target") == _MODEL_FIELD:
                state = json.loads(canon.get("state") or "null")
                found.append(state.get("new"))
                found.extend(r[_ROW_OLD] for r in state.get("rows") or [] if len(r) > _ROW_OLD)
        except (ValueError, TypeError, AttributeError, LookupError):  # not such a request
            return set()
    return {v for v in found if isinstance(v, str) and v}
