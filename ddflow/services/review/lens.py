"""Two gates are two reviews: what each one asks, and whose answer it got (Bf9a9fe4848).

`rubber_duck` and `critic` sent one reviewer the same prompt, and an endpoint that caches its replies
answered the second gate with the first gate's reply. So the prompt names its gate and says what that
gate looks for (`asked`), the record keeps which prompt was sent and which replies came back
(`sources`), and an answer another gate of the item already has is no review of this one
(`own_answer`). A COMBINED review is one review for several gates on purpose; its record says so
(`combined_gates`) and it is never held against the gates it stands for.

Ports and adapters: no IO here. The reply ids come from the reviewer port's own answer, noted where it
is parsed (`transport.note_reply`).
"""

from __future__ import annotations

from typing import Any

from ...core import blobref as B
from ...core.digest import content_digest
from .. import logblobs as LB
from .model import ERROR, PARTIAL, REVIEWED, UNAVAILABLE, ReviewResult

LENSES = {
    "rubber_duck": "walk through the change step by step and check that it does what the intent "
    "claims: name every step, input or state for which it does something else",
    "critic": "try to refute the change and look for what is missing: a wrong design, a test that "
    "would pass without the change, a case nobody handled, a promise the code does not keep",
}

REMEDY = (
    ". Each gate needs its own question: does the project's review_user prompt carry {{ intent }}?"
)


def asked(intent: str, gate: str, definition=None, evidence: dict[str, Any] | None = None) -> str:
    """``intent`` with the question of ``gate``: its lens, or the title of its ``definition`` when it
    has none. The intent of a combined review names every lens already."""
    if (evidence or {}).get("combined_gates"):
        return intent
    lens = LENSES.get(gate) or getattr(definition, "title", "")
    return (
        f"{intent.rstrip()}\n\nThis review is for the {gate} gate alone"
        + (f" -- {lens}" if lens else "")
        + "."
    )


def question(model: str, system: str, user: str) -> str:
    """Which question one request asked of which model. Per request, not per review: a re-run of one
    chunk, or half of one, may repeat what another gate asked in a longer review."""
    return content_digest("\0".join([model, system, user]), errors="replace")


def sources(results: list[ReviewResult]) -> list[dict[str, Any]]:
    """What the record keeps of each reviewer's exchange: the digest of each question it was asked and
    the id of each reply, never their text."""
    kept = []
    for r in results:
        mine = {k: v for k, v in r.origin.items() if k != "retries"}
        kept += [{"reviewer": r.reviewer, **mine}] if mine else []
        kept += r.origin.get("retries") or []  # another reviewer's, for the chunks this one lost
    return kept


def _earlier(it, gate: str, *, own: bool) -> list[tuple[str, Any]]:
    """(gate, its `sources`) of every recorded review of the item: of ``gate`` itself, or of the
    others. A combined review that stood for ``gate`` is its own. A record from before they were kept
    has none and is left out; one that cannot be read back is `blobref.Unavailable`."""
    found = []
    for run in it.gate_history if it is not None else ():
        evidence = run.evidence or {}
        if (run.gate == gate or gate in (evidence.get("combined_gates") or ())) == own:
            if kept := LB.value(evidence, "review_sources"):
                found.append((run.gate, kept))
    return found


def _all(sources: Any, kind: str) -> set[str]:
    return {x for s in sources if isinstance(s, dict) for x in s.get(kind) or ()}


def _not_its_own(res: ReviewResult, it, gate: str) -> str:
    """Why ``res`` is no review for ``gate``, or ""."""
    for other, kept in _earlier(it, gate, own=False):
        if isinstance(kept, B.Unavailable):
            return f"whether the {other} gate already got this answer cannot be told: {kept}"
        if same := _all(kept, "replies") & set(res.origin.get("replies") or ()):
            return f"{len(same)} of its replies went to the {other} gate already" + REMEDY
        if same := _all(kept, "questions") & set(res.origin.get("questions") or ()):
            return f"{len(same)} of its questions were asked for the {other} gate already" + REMEDY
    return ""


def own_answer(res: ReviewResult, it, gate: str, say) -> ReviewResult:
    """``res``, or UNAVAILABLE when another gate of the item already has part of it: the same reply (a
    cache served it) or the same question to the same model. Nothing reviewed the change for ``gate``
    then, and the next reviewer in the order is asked."""
    if res.status not in (REVIEWED, PARTIAL):
        return res
    if why := _not_its_own(res, it, gate):
        # ERROR refuses a `--chunk` re-run and leaves the record it would have merged into as it was.
        res.status = ERROR if res.requested else UNAVAILABLE
        res.reason = f"no second review for {gate}: {why}"
        res.findings, res.reviewed, res.chunks_reviewed = [], [], 0
        return res
    mine = set(res.origin.get("replies") or ())
    if any(mine & _all(kept, "replies") for _g, kept in _earlier(it, gate, own=True)):
        say(f"→ {res.reviewer} gave {gate} a reply of an earlier round again: nothing new was read")
    return res
